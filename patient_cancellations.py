"""Patient-initiated cancellation of a specific WIRC booking."""
import base64
import hashlib
import hmac
import json
import re
import secrets
from uuid import uuid4

from flask import jsonify, make_response, render_template, request
from sqlalchemy.exc import SQLAlchemyError

from appointment_moves import is_empty_legacy_claim
from appointment_trash import PATIENT_CANCELLATION, archive_booking
from wirc_google_calendar import wake_calendar_worker
from models import (Appointment, AppointmentHold, AppointmentReport, BillingEvent,
                    PatientConfirmation, PatientInvoice, db)


def _signature(secret, job_id, starts_at, email):
    message = f"wirc-cancel-v1|{job_id}|{starts_at.isoformat()}|{email}"
    digest = hmac.digest(secret.encode(), message.encode(), "sha256")
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def cancellation_link(secret, job_id, starts_at, email):
    # A fragment keeps the capability out of HTTP request URLs and access logs.
    signature = _signature(secret, job_id, starts_at, email)
    return f"https://wirc.be/agenda/annuler#{job_id}.{signature}"


def register_patient_cancellations(app, *, ensure_schema, csrf_token, now, record_key, queue_alert, wake_mail):
    @app.get("/agenda/annuler")
    def cancellation_page():
        response = make_response(render_template("cancel_booking.html", csrf_token=csrf_token()))
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        return response

    def unavailable():
        db.session.rollback()
        return jsonify(error="Ce lien a expiré ou le rendez-vous a déjà été annulé ou modifié."), 409

    @app.post("/agenda/annuler")
    def cancel_by_email():
        if not secrets.compare_digest(request.form.get("csrf_token", "").encode(), csrf_token().encode()):
            return jsonify(error="Rouvrez le lien de confirmation dans votre e-mail."), 400
        token = request.form.get("token", "")
        action = request.form.get("action")
        if action not in ("preview", "confirm") or not re.fullmatch(r"[a-f0-9-]{36}\.[A-Za-z0-9_-]{43}", token):
            return unavailable()
        job_id, signature = token.split(".")
        ensure_schema()
        try:
            job = db.session.get(PatientConfirmation, job_id)
            if job is None or job.status not in ("sent", "sending", "unconfirmed"):
                return unavailable()
            query = Appointment.query.filter_by(id=job.appointment_id, created_at=job.booked_at)
            if action == "confirm":
                query = query.with_for_update()
            record = query.first()
            if record is None or record.starts_at <= now():
                return unavailable()
            expected = _signature(app.secret_key, job_id, record.starts_at, record.patient_email)
            if not secrets.compare_digest(signature, expected):
                return unavailable()
            if action == "preview":
                return jsonify(moment=record.starts_at.strftime("%d/%m/%Y à %H:%M"))

            key = record_key(record)
            invoice = PatientInvoice.query.filter_by(context_key=key).with_for_update().first()
            report = AppointmentReport.query.filter_by(context_key=key).first()
            if report or (invoice and (invoice.state == "issued" or json.loads(invoice.data_json).get("performed"))):
                return unavailable()
            hold = AppointmentHold.query.filter_by(starts_at=record.starts_at).with_for_update().first()
            if hold:
                if not is_empty_legacy_claim(hold, record_key):
                    return unavailable()
                db.session.delete(hold)

            claimed = PatientConfirmation.query.filter_by(id=job_id).filter(
                PatientConfirmation.status.in_(("sent", "sending", "unconfirmed"))
            ).update({PatientConfirmation.status: "cancelled"}, synchronize_session=False)
            if claimed != 1 or record.starts_at <= now():
                return unavailable()
            fingerprint = hashlib.sha256(token.encode()).hexdigest()
            if not archive_booking(record, key, str(uuid4()), fingerprint, PATIENT_CANCELLATION):
                return unavailable()
            queue_alert(job_id, record.starts_at)
            if invoice:
                db.session.add(BillingEvent(invoice_id=invoice.id, actor="Patient",
                                            message="Rendez-vous annulé via le lien de confirmation"))
            db.session.commit()
            wake_calendar_worker()
            wake_mail()
            return jsonify(cancelled=True)
        except SQLAlchemyError:
            db.session.rollback()
            return jsonify(error="Annulation non confirmée. Veuillez contacter le cabinet."), 503

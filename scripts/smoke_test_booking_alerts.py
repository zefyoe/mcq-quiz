"""Verify private WIRC booking alerts using an isolated database and fake Gmail."""
import base64
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
import os
from pathlib import Path
import re
import sys
import tempfile
from unittest.mock import MagicMock, patch
from uuid import uuid4


with tempfile.TemporaryDirectory(prefix="wirc-booking-alerts-") as directory:
    os.environ.update(
        PRACTICE_PROFILE="wirc",
        WIRC_DATABASE_URL="sqlite:///" + str(Path(directory) / "alerts.db"),
        APPOINTMENT_PRACTICE_ADDRESS="Adresse fictive",
        APPOINTMENT_BOOKING_ENABLED="1",
        PUBLIC_SITE_MODE="active",
        SECRET_KEY="booking-alert-test-only",
        GOOGLE_OAUTH_CLIENT_ID="test",
        GOOGLE_OAUTH_CLIENT_SECRET="test",
        GOOGLE_OAUTH_REDIRECT_URI="https://wirc.be/auth/google/callback",
    )
    os.environ.pop("RENDER", None)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app import app, appointment_report_key, user_has_admin_access
    from booking_alerts import CANCELLATIONS, deliver_booking_alert, deliver_cancellation_alert
    from wirc_google_calendar import pending_changes, sync_event
    from models import GoogleCalendarEvent
    from patient_confirmations import deliver_patient_confirmation
    from models import PatientConfirmation
    from gmail_reporting import GmailConnectionError
    from models import Appointment, BookingAlert, GmailConnection, User, db

    app.config["TESTING"] = True
    base = "https://wirc.be"
    settings_url = "/admin/appointments/booking-alerts"
    with app.app_context():
        user = User(email="y@bymed.be", is_admin=True)
        user.set_password("test-password")
        db.session.add(user)
        db.session.commit()
        user_id = user.id

    admin, public = app.test_client(), app.test_client()
    admin.post("/login", base_url=base, data={"email": "y@bymed.be", "password": "test-password"})
    with patch("app.agenda_now", return_value=datetime(2026, 11, 26, 12)):
        initial = admin.get("/admin/appointments", base_url=base)
        admin_csrf = re.search(r'name="csrf_token" value="([^"]+)"', initial.text)[1]
        page = public.get("/agenda", base_url=base)
        public_csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]

        def configure(enabled, csrf=admin_csrf):
            return admin.post(settings_url, base_url=base,
                headers={"X-Requested-With": "XMLHttpRequest"},
                data={"enabled": enabled, "csrf_token": csrf, "recipient": "other@example.invalid"})

        def book(stamp, email="patient@example.invalid"):
            return public.post("/agenda/book", base_url=base, data={
                "csrf_token": public_csrf, "slot_start": stamp,
                "patient_name": "Patient Strictement Fictif", "patient_email": email,
                "inami_code": "459712",
            })

        assert "Notifications Gmail" in initial.text and "Notifications Gmail" not in page.text
        assert public.post(settings_url, base_url=base).status_code == 302
        assert configure("1", "incorrect").status_code == 400
        assert configure("1").status_code == 409
        assert book("2026-12-03T08:00").mimetype == "application/pdf"
        with app.app_context():
            assert BookingAlert.query.count() == 0
            db.session.add(GmailConnection(user_id=user_id, email="y@bymed.be",
                google_subject="verified-test-account", encrypted_refresh_token="test"))
            db.session.commit()
        assert configure("1").json["email"] == "y@bymed.be"
        assert configure("1").json["email"] == "y@bymed.be"  # Repeat activation is harmless.
        assert book("2026-12-03T08:10").mimetype == "application/pdf"
        assert book("2026-12-03T08:10").status_code == 409
        with app.app_context():
            assert BookingAlert.query.count() == 1
            assert Appointment.query.count() == 2

        # Process the queued notice with no logged-in Flask request.
        credentials = MagicMock(token="test-access")
        cipher = MagicMock()
        cipher.decrypt.return_value = b"test-refresh"
        response = MagicMock()
        response.json.return_value = {"id": "fake-gmail-message"}
        with app.app_context(), patch("gmail_reporting.Credentials", return_value=credentials), \
                patch("gmail_reporting.token_cipher", return_value=cipher), \
                patch("gmail_reporting.requests.post", return_value=response) as transport:
            assert deliver_booking_alert(secret=app.secret_key, can_use_account=user_has_admin_access)
            assert not deliver_booking_alert(secret=app.secret_key, can_use_account=user_has_admin_access)
            assert transport.call_count == 1
            payload = transport.call_args.kwargs["json"]["raw"]
            mail = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(payload))
            assert mail["To"] == mail["From"] == "y@bymed.be"
            body = mail.get_body().get_content()
            assert "03/12/2026 à 08:10" in body and "https://wirc.be/admin/appointments" in body
            assert all(value not in body for value in ("Fictif", "459712", "patient@example.invalid"))
            assert list(mail.iter_attachments()) == []
            assert BookingAlert.query.one().status == "sent"

        # A provider timeout must leave booking intact and must not trigger a second send.
        from report_mail import ReportMailError
        assert book("2026-12-03T08:20").mimetype == "application/pdf"
        with app.app_context(), patch("booking_alerts.send_gmail_booking_alert", side_effect=ReportMailError("timeout")) as send:
            assert deliver_booking_alert(secret=app.secret_key, can_use_account=user_has_admin_access)
            assert not deliver_booking_alert(secret=app.secret_key, can_use_account=user_has_admin_access)
            assert send.call_count == 1
            assert BookingAlert.query.filter_by(status="unconfirmed").count() == 1
            assert Appointment.query.count() == 3
        assert "Dernier envoi non confirmé" in admin.get("/admin/appointments", base_url=base).text

        # A disabled subscription cannot deliver queued alerts after reactivation.
        assert book("2026-12-03T08:30").mimetype == "application/pdf"
        assert configure("0").json["email"] is None
        assert configure("1").json["email"] == "y@bymed.be"
        with app.app_context(), patch("booking_alerts.send_gmail_booking_alert") as send:
            assert not deliver_booking_alert(secret=app.secret_key, can_use_account=user_has_admin_access)
            send.assert_not_called()
        assert configure("0").json["email"] is None

        # Patient confirmations are independent of the practitioner's personal alerts.
        def deliver():
            return deliver_patient_confirmation(secret=app.secret_key, can_use_account=user_has_admin_access,
                                                local_now=lambda: datetime(2026, 11, 26, 12))

        with app.app_context():
            assert PatientConfirmation.query.count() == 4  # conflicting second submit created no message
        assert book("2026-12-03T08:40", "").headers.get("X-WIRC-Confirmation") is None
        assert book("2026-12-03T08:50", "a@invalid.be,b@invalid.be").status_code == 400
        manual = admin.post("/admin/appointments/book", base_url=base, data={
            "csrf_token": admin_csrf, "slot_start": "2026-12-03T08:50", "inami_code": "459712",
            "patient_name": "Patient Manuel", "patient_email": "desk@example.invalid"})
        assert manual.status_code == 302 and "error=" not in manual.location
        with app.app_context(), patch("gmail_reporting.Credentials", return_value=credentials), \
                patch("gmail_reporting.token_cipher", return_value=cipher), \
                patch("gmail_reporting.requests.post", return_value=response) as transport:
            assert PatientConfirmation.query.count() == 5
            while deliver():
                pass
            assert transport.call_count == 5
            times = set()
            ids = set()
            links = {}
            for call in transport.call_args_list:
                message = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(call.kwargs["json"]["raw"]))
                body = message.get_body().get_content()
                times.add(re.search(r"03/12/2026 à (08:\d\d)", body)[1])
                ids.add(message["Message-ID"])
                time = re.search(r"03/12/2026 à (08:\d\d)", body)[1]
                links[time] = re.search(r"https://wirc.be/agenda/annuler#(\S+)", body)[1]
                assert message["To"] == ("desk@example.invalid" if "08:50" in body else "patient@example.invalid")
                assert message["From"] == "y@bymed.be" and not message["Cc"] and not message["Bcc"]
                assert all(x in body for x in ("WIRC", "Adresse fictive", "0469 15 56 53"))
                assert all(x not in body for x in ("Fictif", "459712", "/admin"))
            assert times == {"08:00", "08:10", "08:20", "08:30", "08:50"} and len(ids) == 5

        # Follow the link on a different device. Opening the link must be read-only.
        patient = app.test_client()
        path = "/agenda/annuler"
        landing = patient.get(path, base_url=base)
        assert landing.status_code == 200 and landing.headers['Cache-Control']=='private, no-store'
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', landing.text)[1]
        def cancel(token, action="confirm", csrf_value=csrf):
            return patient.post(path, base_url=base, data={
                "token":token, "action":action, "csrf_token":csrf_value})
        assert len(set(links.values())) == 5
        link = links["08:10"]
        assert cancel(link, "preview").json == {"moment":"03/12/2026 à 08:10"}
        assert cancel(link, csrf_value="wrong").status_code == 400
        assert cancel(link[:-1] + ("A" if link[-1]!="A" else "B")).status_code == 409
        with patch("app.agenda_now", return_value=datetime(2026,12,3,8,10)):
            assert cancel(link).status_code == 409
        with app.app_context():
            assert Appointment.query.count()==6
            assert not BookingAlert.query.filter_by(subscription=CANCELLATIONS).count()
            moved = Appointment.query.filter_by(starts_at=datetime(2026,12,3,8,50)).one()
            payload = dict(csrf_token=admin_csrf, appointment_id=moved.id, move_token=str(uuid4()),
                expected_start=moved.starts_at.isoformat(), expected_key=appointment_report_key(moved),
                target_start="2026-12-10T10:40", notify_patient="1")
            day = datetime(2026,12,3)
            key, timing = next((key, timing) for key,timing in pending_changes(day)
                               if timing[0] == datetime(2026,12,3,8,10))
            db.session.add(GoogleCalendarEvent(booking_key=key, event_id="fake-event", synced=True,
                starts_at=timing[0], duration_minutes=timing[1]))
            db.session.commit()
        slots = admin.get("/admin/appointments/desk/slots?date=2026-12-10", base_url=base).json["slots"]
        assert payload["target_start"] in slots
        assert "2026-12-03T08:10" not in admin.get("/admin/appointments/desk/slots?date=2026-12-03", base_url=base).json["slots"]
        with patch("appointment_moves.wake_calendar_worker") as wake_move:
            for _ in range(2):
                result = admin.post("/admin/appointments/move", base_url=base, data=payload)
                assert result.status_code==200, result.json
            wake_move.assert_called_once_with()
        with app.app_context(), patch("patient_confirmations.send_patient_confirmation") as send:
            assert deliver() and not deliver()
            send.assert_called_once()
            assert send.call_args.kwargs["recipient"] == "desk@example.invalid"
            new_link = send.call_args.kwargs["cancel_url"].split("#")[1]
        assert cancel(new_link, "preview").json == {"moment":"10/12/2026 à 10:40"}
        assert cancel(links["08:50"]).status_code==409
        with patch("patient_cancellations.wake_calendar_worker") as wake:
            assert cancel(link).json == {"cancelled":True}
            assert cancel(link).status_code == 409
            wake.assert_called_once_with()
        def cancellation():
            return deliver_cancellation_alert(secret=app.secret_key, can_use_account=user_has_admin_access)
        with app.app_context(), patch("wirc_google_calendar.calendar_request") as google:
            assert pending_changes(day)[0] == (key, None)
            assert sync_event("test-token", "test-calendar", key, None)
            google.assert_called_once_with("test-token", "DELETE",
                "/calendars/test-calendar/events/fake-event?sendUpdates=none")
            assert not GoogleCalendarEvent.query.count()
        with app.app_context(), patch("gmail_reporting.Credentials", return_value=credentials), \
                patch("gmail_reporting.token_cipher", return_value=cipher), \
                patch("gmail_reporting.requests.post", return_value=response) as transport:
            assert cancellation() and not cancellation()
            assert BookingAlert.query.filter_by(subscription=CANCELLATIONS).one().status=="sent"
            assert transport.call_count==1
            raw = transport.call_args.kwargs["json"]["raw"]
            notice = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw))
            assert notice["To"] == notice["From"] == "y@bymed.be"
            assert "annulé" in notice["Subject"]
            body = notice.get_body().get_content()
            assert "03/12/2026 à 08:10" in body and "?date=2026-12-03" in body
            assert all(value not in body for value in ("Fictif", "459712", "patient@example.invalid", link))
        trash = admin.get("/admin/appointments/trash",base_url=base).json["items"]
        assert len(trash)==1 and trash[0]["patient_cancelled"]
        assert book("2026-12-03T08:10", "").status_code==200
        assert cancel(link).status_code==409
        assert cancel(links["08:20"]).status_code==200
        with app.app_context(), patch("booking_alerts.send_gmail_message", side_effect=GmailConnectionError("expired")):
            assert cancellation() and not cancellation()
            retry = BookingAlert.query.filter_by(subscription=CANCELLATIONS, status="retry").one()
            retry.attempted_at -= timedelta(minutes=6)
            db.session.commit()
        with app.app_context(), patch("booking_alerts.send_gmail_message", side_effect=ReportMailError("timeout")) as send:
            assert cancellation() and not cancellation()
            assert send.call_count==1
            assert BookingAlert.query.filter_by(subscription=CANCELLATIONS, status="unconfirmed").count()==1
        trash = admin.get("/admin/appointments/trash",base_url=base).json["items"]
        restored = next(r for r in trash if r["starts_at"]=="2026-12-03T08:20")
        assert admin.post("/admin/appointments/trash/"+restored["token"]+"/restore",base_url=base,
                          data={"csrf_token":admin_csrf}).status_code==200
        assert cancel(links["08:20"]).status_code==409
        with app.app_context():
            assert Appointment.query.count()==6
            assert Appointment.query.filter_by(starts_at=datetime(2026,12,3,8,10)).one().patient_email==""

        assert book("2026-12-03T09:00").headers["X-WIRC-Confirmation"] == "queued"
        with app.app_context(), patch("patient_confirmations.send_patient_confirmation",
                                     side_effect=GmailConnectionError("expired")):
            assert deliver() and not deliver()
            job = PatientConfirmation.query.filter_by(status="retry").one()
            job.next_attempt = datetime.now(timezone.utc).replace(tzinfo=None)
            db.session.commit()
        with app.app_context(), patch("patient_confirmations.send_patient_confirmation", side_effect=ReportMailError("timeout")) as send:
            assert deliver() and not deliver()
            assert send.call_count == 1 and PatientConfirmation.query.filter_by(status="unconfirmed").count() == 1

        assert book("2026-12-03T09:10").headers["X-WIRC-Confirmation"] == "queued"
        with app.app_context(), patch("patient_confirmations.send_patient_confirmation") as send:
            record = Appointment.query.filter_by(starts_at=datetime(2026, 12, 3, 9, 10)).one()
            db.session.delete(record)
            db.session.commit()
            assert deliver() and not deliver()
            send.assert_not_called()
            assert PatientConfirmation.query.filter_by(status="skipped").count() == 1

    with app.app_context():
        db.engine.dispose()
    print("PASS: patient confirmations, cross-week moves with renewed link, automatic cancellation alerts, Google removal, retry handling and duplicate suppression.")

"""Transactional delivery queue for WIRC appointment confirmations."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select, update

from gmail_reporting import GmailConnectionError, GmailRejectedError, send_patient_confirmation
from models import Appointment, BookingAlertSettings, GmailConnection, PatientConfirmation, User, db
from report_mail import ReportMailError
from patient_cancellations import cancellation_link


def queue_patient_confirmation(appointment):
    # Flush within the booking transaction to obtain its persistent identity.
    db.session.flush()
    db.session.add(PatientConfirmation(
        id=str(uuid4()), appointment_id=appointment.id, booked_at=appointment.created_at,
    ))


def queue_move_confirmation(appointment):
    # Keep one job per appointment. Rotate its ID so an earlier link cannot
    # revive even if the patient eventually returns to the original time.
    job = PatientConfirmation.query.filter_by(appointment_id=appointment.id,
        booked_at=appointment.created_at).with_for_update().first()
    if job is None:
        queue_patient_confirmation(appointment)
    else:
        job.id = str(uuid4())
        job.status = "pending"
        job.next_attempt = datetime.utcnow()


def confirmation_sender(can_use_account):
    # Use the practice owner's connected Gmail, even when self-notifications are off.
    owner = User.query.filter_by(email="y@bymed.be").first()
    if owner and can_use_account(owner):
        connection = db.session.get(GmailConnection, owner.id)
        if connection and connection.email.lower() == owner.email.lower():
            return connection
    settings = db.session.get(BookingAlertSettings, 1)
    if settings:
        owner = db.session.get(User, settings.user_id)
        connection = db.session.get(GmailConnection, settings.user_id)
        if (owner and can_use_account(owner) and connection
                and owner.email.lower() == connection.email.lower()
                and settings.email == connection.email and settings.google_subject == connection.google_subject):
            return connection
    return None


def deliver_patient_confirmation(*, secret, can_use_account, local_now):
    now = datetime.utcnow()
    # A worker may have died after Gmail accepted a message. Avoid a blind resend.
    db.session.execute(update(PatientConfirmation).where(
        PatientConfirmation.status == "sending", PatientConfirmation.next_attempt <= now,
    ).values(status="unconfirmed"))
    ready = ("pending", "retry")
    job = db.session.scalar(select(PatientConfirmation).where(
        PatientConfirmation.status.in_(ready), PatientConfirmation.next_attempt <= now,
    ).order_by(PatientConfirmation.next_attempt, PatientConfirmation.id).limit(1))
    if job is None:
        db.session.commit()
        return False

    job_id = job.id
    booking = db.session.execute(select(Appointment.patient_email, Appointment.starts_at).where(
        Appointment.id == job.appointment_id, Appointment.created_at == job.booked_at,
    )).one_or_none()
    mailbox = None
    status = "skipped"
    if booking and booking.patient_email and booking.starts_at > local_now():
        connection = confirmation_sender(can_use_account)
        if connection:
            mailbox = SimpleNamespace(email=connection.email, encrypted_refresh_token=connection.encrypted_refresh_token)
        status = "sending" if mailbox else "retry"

    claimed = db.session.execute(update(PatientConfirmation).where(
        PatientConfirmation.id == job_id, PatientConfirmation.status.in_(ready),
        PatientConfirmation.next_attempt <= now,
    ).values(status=status, next_attempt=now + timedelta(minutes=3))).rowcount
    db.session.commit()
    db.session.remove()
    if not claimed or mailbox is None:
        return bool(claimed)

    try:
        send_patient_confirmation(connection=mailbox, secret=secret, recipient=booking.patient_email,
                                  starts_at=booking.starts_at, confirmation_id=job_id,
                                  cancel_url=cancellation_link(secret, job_id, booking.starts_at, booking.patient_email))
        status = "sent"
    except (GmailConnectionError, GmailRejectedError):
        status = "retry"
    except ReportMailError:
        status = "unconfirmed"
    db.session.execute(update(PatientConfirmation).where(
        PatientConfirmation.id == job_id, PatientConfirmation.status == "sending",
    ).values(status=status, next_attempt=datetime.utcnow() + timedelta(minutes=5)))
    db.session.commit()
    return True

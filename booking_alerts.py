"""Private Gmail alerts for committed online bookings."""
from datetime import datetime, timedelta
from threading import Event, Thread
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import SQLAlchemyError

from gmail_reporting import GmailConnectionError, GmailRejectedError, send_gmail_booking_alert, send_gmail_message
from patient_confirmations import confirmation_sender, deliver_patient_confirmation
from models import BookingAlert, BookingAlertSettings, GmailConnection, User, db
from report_mail import ReportMailError

_wakeup = Event()
# Booking subscriptions are UUIDs. Patient cancellations go to the practice
# mailbox independently of the optional alerts for new online appointments.
CANCELLATIONS = "wirc-patient-cancellation"


def alert_settings():
    return db.session.get(BookingAlertSettings, 1)


def set_alert_mailbox(connection):
    """Enable the current verified mailbox, or disable future deliveries."""
    if connection is None:
        db.session.execute(delete(BookingAlertSettings).where(BookingAlertSettings.id == 1))
        return

    db.session.execute(text(
        "INSERT INTO booking_alert_settings (id, subscription, user_id, google_subject, email) "
        "VALUES (1, :subscription, :user_id, :google_subject, :email) "
        "ON CONFLICT (id) DO NOTHING"
    ), dict(subscription=str(uuid4()), user_id=connection.user_id,
            google_subject=connection.google_subject, email=connection.email))


def alert_status(settings):
    if settings is None:
        return None
    return db.session.scalar(
        select(BookingAlert.status)
        .where(BookingAlert.subscription == settings.subscription)
        .order_by(BookingAlert.created_at.desc(), BookingAlert.id.desc())
        .limit(1)
    )


def queue_booking_alert(starts_at):
    """Add a notice to the same transaction as the confirmed appointment."""
    settings = alert_settings()
    if settings is None:
        return False
    db.session.add(BookingAlert(id=str(uuid4()), subscription=settings.subscription, starts_at=starts_at))
    return True


def wake_booking_alert_worker():
    _wakeup.set()


def queue_cancellation_alert(job_id, starts_at):
    db.session.add(BookingAlert(id=job_id, subscription=CANCELLATIONS, starts_at=starts_at))


def deliver_cancellation_alert(*, secret, can_use_account):
    now = datetime.utcnow()
    ready = (
        BookingAlert.subscription == CANCELLATIONS,
        (BookingAlert.status == "pending") |
        ((BookingAlert.status == "retry") & (BookingAlert.attempted_at <= now - timedelta(minutes=5))),
    )
    alert = db.session.execute(select(BookingAlert.id, BookingAlert.starts_at).where(*ready)
        .order_by(BookingAlert.created_at, BookingAlert.id).limit(1)).first()
    if not alert:
        db.session.commit()
        return False
    connection = confirmation_sender(can_use_account)
    mailbox = None
    if connection:
        mailbox = SimpleNamespace(email=connection.email, encrypted_refresh_token=connection.encrypted_refresh_token)
    claimed = db.session.execute(update(BookingAlert).where(BookingAlert.id == alert.id, *ready)
        .values(status="sending" if mailbox else "retry", attempted_at=now)).rowcount
    db.session.commit()
    db.session.remove()
    if not claimed or not mailbox:
        return bool(claimed)

    try:
        send_gmail_message(connection=mailbox, secret=secret, recipient=mailbox.email,
            message_key="wirc-cancellation-" + alert.id, subject="WIRC · Rendez-vous annulé",
            body=(f"Le patient a annulé le rendez-vous du {alert.starts_at:%d/%m/%Y à %H:%M} "
                  f"(heure de Bruxelles).\n\nVoir la journée dans l’agenda interne\n"
                  f"https://wirc.be/admin/appointments?date={alert.starts_at:%Y-%m-%d}\n"))
        status = "sent"
    except (GmailConnectionError, GmailRejectedError):
        status = "retry"
    except ReportMailError:
        status = "unconfirmed"
    db.session.execute(update(BookingAlert).where(BookingAlert.id == alert.id,
        BookingAlert.status == "sending").values(status=status))
    db.session.commit()
    return True


def deliver_booking_alert(*, secret, can_use_account):
    now = datetime.utcnow()
    # If a process stopped after claiming a send, Gmail may already have it.
    # Mark those attempts unconfirmed instead of sending a second email.
    db.session.execute(update(BookingAlert).where(
        BookingAlert.status == "sending",
        BookingAlert.attempted_at < now - timedelta(minutes=3),
    ).values(status="unconfirmed"))
    settings = alert_settings()
    active_subscription = (
        select(BookingAlertSettings.subscription).where(BookingAlertSettings.id == 1)
    )
    alert = None
    if settings is not None:
        alert = db.session.scalar(select(BookingAlert).where(
            BookingAlert.subscription == settings.subscription, BookingAlert.status == "pending"
        ).order_by(BookingAlert.created_at, BookingAlert.id).limit(1))
    if alert is None:
        db.session.commit()
        return False

    alert_id, starts_at, subscription = alert.id, alert.starts_at, alert.subscription
    connection = db.session.get(GmailConnection, settings.user_id)
    owner = db.session.get(User, settings.user_id)
    valid = (connection is not None and can_use_account(owner)
             and settings.email == connection.email
             and settings.google_subject == connection.google_subject
             and owner.email.lower() == connection.email.lower())
    # Claim atomically across requests, worker restarts and overlapping deploys.
    claimed = db.session.execute(update(BookingAlert).where(
        BookingAlert.id == alert_id,
        BookingAlert.status == "pending",
        BookingAlert.subscription.in_(active_subscription),
    ).values(status="sending" if valid else "reconnect", attempted_at=now)).rowcount
    mailbox = SimpleNamespace(email=connection.email, encrypted_refresh_token=connection.encrypted_refresh_token) if valid else None
    db.session.commit()
    db.session.remove()
    if not claimed:
        return False
    if mailbox is None:
        return True

    try:
        send_gmail_booking_alert(connection=mailbox, secret=secret, starts_at=starts_at, alert_id=alert_id)
        status = "sent"
    except GmailConnectionError:
        status = "reconnect"
    except ReportMailError:
        status = "unconfirmed"
    db.session.execute(update(BookingAlert).where(
        BookingAlert.id == alert_id, BookingAlert.subscription == subscription
    ).values(status=status))
    db.session.commit()
    return True


def start_booking_alert_worker(app, can_use_account, local_now):
    def run():
        while True:
            _wakeup.clear()
            try:
                with app.app_context():
                    while True:
                        cancellation = deliver_cancellation_alert(secret=app.secret_key, can_use_account=can_use_account)
                        patient = deliver_patient_confirmation(secret=app.secret_key, can_use_account=can_use_account,
                                                               local_now=local_now)
                        practitioner = deliver_booking_alert(secret=app.secret_key, can_use_account=can_use_account)
                        if not (cancellation or patient or practitioner):
                            break
            except SQLAlchemyError:
                app.logger.warning("Booking alert storage unavailable; will check again.")
            except Exception:
                app.logger.error("Booking alert stopped mid-attempt; delivery status will be checked.")
            _wakeup.wait(timeout=15)

    Thread(target=run, name="booking-alerts", daemon=True).start()

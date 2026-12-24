"""Google sign-in and Gmail sending, with encrypted server-side credentials."""
import base64
import hashlib
import os
from email.message import EmailMessage
from functools import partial

from cryptography.fernet import Fernet, InvalidToken
from google_auth_oauthlib.flow import Flow
from google.oauth2 import id_token
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request as GoogleRequest
from google.auth.exceptions import GoogleAuthError
import requests

from report_mail import ReportMailError
from practice_settings import APPOINTMENT_PHONE, PRACTICE_NAME, practice_address

GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.send"
SCOPES = ["openid", "https://www.googleapis.com/auth/userinfo.email", GMAIL_SCOPE]


def google_oauth_configured():
    return all(os.environ.get(key, "").strip() for key in (
        "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_OAUTH_REDIRECT_URI"))


def google_flow(*, state=None, verifier=None, scopes=SCOPES):
    return Flow.from_client_config({"web": {
        "client_id": os.environ["GOOGLE_OAUTH_CLIENT_ID"],
        "client_secret": os.environ["GOOGLE_OAUTH_CLIENT_SECRET"],
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
    }}, scopes=scopes, state=state,
        redirect_uri=os.environ["GOOGLE_OAUTH_REDIRECT_URI"],
        code_verifier=verifier, autogenerate_code_verifier=verifier is None)


def verified_google_identity(credentials, nonce):
    if not credentials.id_token:
        raise ValueError("Google identity is missing")
    claims = id_token.verify_oauth2_token(credentials.id_token, partial(GoogleRequest(), timeout=20),
                                        os.environ["GOOGLE_OAUTH_CLIENT_ID"])
    if claims.get("nonce") != nonce or claims.get("email_verified") is not True or not claims.get("sub"):
        raise ValueError("Google identity was not verified")
    return claims


def token_cipher(secret):
    key = hashlib.sha256(("gmail-reporting-token:" + secret).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


class GmailConnectionError(ReportMailError):
    """The Gmail request could not be authenticated before sending."""


class GmailRejectedError(ReportMailError):
    """Gmail explicitly rejected the send request."""


def send_gmail_message(*, connection, secret, recipient, message_key, subject, body, pdf=None, filename=None):
    try:
        refresh_token = token_cipher(secret).decrypt(connection.encrypted_refresh_token.encode()).decode()
        credentials = Credentials(token=None, refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=os.environ["GOOGLE_OAUTH_CLIENT_ID"],
            client_secret=os.environ["GOOGLE_OAUTH_CLIENT_SECRET"], scopes=SCOPES)
        credentials.refresh(partial(GoogleRequest(), timeout=20))
    except (InvalidToken, GoogleAuthError, requests.RequestException, ValueError, KeyError):
        raise GmailConnectionError("La connexion Gmail a expiré. Reconnectez votre compte Google.") from None
    message = EmailMessage()
    message["From"] = connection.email
    message["To"] = recipient
    message["Subject"] = subject
    message["Message-ID"] = f"<{message_key}@{connection.email.rsplit('@',1)[-1]}>"
    message.set_content(body)
    if pdf is not None:
        message.add_attachment(pdf, maintype="application", subtype="pdf", filename=filename)
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    try:
        response = requests.post("https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
            headers={"Authorization": "Bearer " + credentials.token}, json={"raw": raw}, timeout=20)
        if response.status_code in (401, 403, 429):
            raise GmailRejectedError("Gmail a refusé la demande. Vérifiez la connexion et le quota d’envoi.")
        response.raise_for_status()
        result = response.json()
        if not result.get("id"):
            raise ValueError("missing Gmail message id")
    except (requests.RequestException, ValueError):
        raise ReportMailError("Gmail n’a pas confirmé l’envoi. Vérifiez les messages envoyés avant de réessayer.") from None
    return result["id"]


def send_gmail_report(*, connection, secret, recipient, pdf, message_key):
    return send_gmail_message(connection=connection,secret=secret,recipient=recipient,pdf=pdf,message_key=message_key,
        subject="Compte rendu radiologique - "+PRACTICE_NAME,
        body="Bonjour,\n\nVeuillez trouver en pièce jointe le compte rendu radiologique.\n\n"+PRACTICE_NAME,
        filename="compte-rendu-radiologique.pdf")


def send_gmail_invoice(*, connection, secret, recipient, pdf, number, message_key, no_payment=False):
    note = ("Aucun paiement ne vous est demandé." if no_payment else
            "Les coordonnées bancaires, la communication et l’échéance figurent sur le document.")
    return send_gmail_message(connection=connection,secret=secret,recipient=recipient,pdf=pdf,message_key=message_key,
        subject="Votre facture "+number+" - "+PRACTICE_NAME,
        body="Bonjour,\n\nVeuillez trouver votre facture en pièce jointe. "+note+"\n\n"+PRACTICE_NAME,
        filename="facture-"+number+".pdf")


def send_gmail_booking_alert(*, connection, secret, starts_at, alert_id):
    moment = starts_at.strftime("%d/%m/%Y à %H:%M")
    return send_gmail_message(
        connection=connection,
        secret=secret,
        recipient=connection.email,
        message_key="wirc-booking-" + alert_id,
        subject="WIRC · Nouveau rendez-vous",
        body=f"Un rendez-vous a été confirmé pour le {moment} (heure de Bruxelles).\n\n"
             "Ouvrir l’agenda interne : https://wirc.be/admin/appointments\n",
    )

def send_patient_confirmation(*, connection, secret, recipient, starts_at, confirmation_id, cancel_url):
    return send_gmail_message(
        connection=connection, secret=secret, recipient=recipient,
        message_key="wirc-confirmation-" + confirmation_id,
        subject="Confirmation de votre rendez-vous · WIRC",
        body=(f"Bonjour,\n\nVotre rendez-vous est confirmé pour le {starts_at:%d/%m/%Y} "
              f"à {starts_at:%H:%M} (heure de Bruxelles).\n\n"
              f"Lieu : {practice_address()}\n\n"
              f"Pour annuler votre rendez-vous, ouvrez ce lien personnel et confirmez l’annulation "
              f"avant l’heure prévue.\n{cancel_url}\n\n"
              f"Pour modifier votre rendez-vous, "
              f"appelez le {APPOINTMENT_PHONE}.\n\n{PRACTICE_NAME}"),
    )

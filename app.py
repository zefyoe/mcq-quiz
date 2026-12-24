import os
import random
import re
import json
import secrets
import hashlib
import csv
from zoneinfo import ZoneInfo
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from io import BytesIO, StringIO
from urllib.parse import urlparse

from flask import Flask, abort, g, jsonify, make_response, render_template, request, session, redirect, url_for
from flask.sessions import SecureCookieSessionInterface
from flask_login import (
    LoginManager,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from flask_compress import Compress
from sqlalchemy import DateTime, bindparam, func, inspect, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy.orm import defer, load_only
from whitenoise import WhiteNoise
from werkzeug.utils import secure_filename
from PIL import Image, UnidentifiedImageError
from pypdf import PdfReader
from pypdf.errors import PdfReadError

try:
    import stripe
except ImportError:  # Keep the application runnable until the payment package is installed.
    stripe = None

from core_radiology import get_core_section, get_core_sections, load_core_section
from cardiothoracic import load_cardiothoracic_questions
from gastrointestinal_anatomy import load_gastrointestinal_anatomy_questions
from localization import (
    DEFAULT_LANGUAGE,
    SUPPORTED_LANGUAGES,
    latinize_anatomy_term,
    translate_ui,
)
from inami_ultrasound_catalog import (
    INAMI_CONSULTATION_CODE,
    INAMI_TARIFF_EFFECTIVE_DATE,
    INAMI_ULTRASOUND_BY_CODE,
    INAMI_ULTRASOUND_GROUPS,
)
from appointment_confirmation import create_appointment_confirmation_pdf
from radiology_report import create_radiology_report_pdf
from historical_dossiers import register_historical_dossiers, historical_riziv_rows
from appointment_moves import register_appointment_moves
from appointment_trash import register_appointment_trash
import reception
from models import ReceptionGrant, BillingEvent, InvoiceDocumentArchive
from internal_invoices import register_internal_invoices, report_billing, report_radiologists
from patient_confirmations import queue_move_confirmation, queue_patient_confirmation, confirmation_sender
from patient_cancellations import register_patient_cancellations
from booking_alerts import (
    CANCELLATIONS, alert_settings, alert_status, queue_booking_alert, queue_cancellation_alert, set_alert_mailbox,
    start_booking_alert_worker, wake_booking_alert_worker,
)
from wirc_google_calendar import (
    CALENDAR_SCOPE, CALENDAR_SCOPES, CalendarError, calendar_connection,
    start_calendar_worker, store_calendar_consent, wake_calendar_worker,
)
from wirc_search import register_wirc_search, search_metadata
from models import (
    AppointmentBookingSettings, AppointmentMoveReceipt, AppointmentTrash,
    BookingAlert, BookingAlertSettings, PatientConfirmation, GoogleCalendarConnection, GoogleCalendarEvent,
)
from practice_settings import (AGENDA_ONLY, APPOINTMENT_PHONE, APPOINTMENT_PHONE_URI, PRACTICE_NAME, PRACTICE_SHORT_NAME,
    PRACTICE_ENGLISH_NAME, PUBLIC_CLOSURE_MESSAGE, PUBLIC_BOOKING_ENABLED, BOOKING_START_DATE, practice_address)
from inami_ultrasound_catalog import INTERNAL_INAMI_CHOICES, INTERNAL_INAMI_CODES
from report_mail import ReportMailError, report_mail_configured, send_report_pdf, valid_email
from gmail_reporting import (GMAIL_SCOPE, google_oauth_configured, google_flow,
                             verified_google_identity, token_cipher, send_gmail_report, send_gmail_invoice)
from models import InvoiceSettings, PatientInvoice, InvoiceSequence, InvoiceDelivery
from models import Appointment, AppointmentHold, AppointmentReport, AppointmentPatientDetails, AppointmentSlotOverride, HistoricalDossier, HistoricalDocument, InternalRegisterExclusion, GmailConnection, LoginEvent, QuestionProgress, QuizAttempt, db, Question, User
from questions_data import questions

try:
    from anatomy_answer_bank import IMAGE_QUESTION_OVERRIDES, STATIC_QUESTION_OVERRIDES
except ImportError:
    IMAGE_QUESTION_OVERRIDES = {}
    STATIC_QUESTION_OVERRIDES = {}


# -------------------------
# App + DB config
# -------------------------

def build_database_uri() -> str:
    if AGENDA_ONLY:
        uri = os.environ.get("WIRC_DATABASE_URL", "").strip()
        if not uri or uri == os.environ.get("DATABASE_URL"):
            raise RuntimeError("WIRC requires its own WIRC_DATABASE_URL. Do not reuse the former practice database.")
    else:
        uri = os.environ.get("DATABASE_URL", "sqlite:///quiz.db")

    if uri.startswith("postgres://"):
        uri = uri.replace("postgres://", "postgresql://", 1)

    if uri.startswith("postgresql://") and not uri.startswith("postgresql+psycopg://"):
        uri = uri.replace("postgresql://", "postgresql+psycopg://", 1)

    return uri


class BymedSessionInterface(SecureCookieSessionInterface):
    """Share authenticated sessions between the Anatomy and CORE subdomains."""

    def get_cookie_domain(self, app):
        hostname = request.host.split(":", 1)[0].lower()
        if hostname == "bymed.be" or hostname.endswith(".bymed.be"):
            return ".bymed.be"
        # Keep localhost and the Render preview domain isolated from production.
        return None


app = Flask(__name__)
app.session_interface = BymedSessionInterface()
database_uri = build_database_uri()
app.config["SQLALCHEMY_DATABASE_URI"] = database_uri
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=7)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-only-change-me")
app.config["APPOINTMENT_BOOKING_ENABLED"] = PUBLIC_BOOKING_ENABLED
app.config["UPLOAD_FOLDER"] = os.path.join(app.static_folder, "uploads", "questions")
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = timedelta(days=7)
app.config["STATIC_ASSET_VERSION"] = str(
    int(os.path.getmtime(os.path.join(app.static_folder, "style.css")))
)

if database_uri.startswith("postgresql+psycopg://"):
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_pre_ping": True,
        "pool_recycle": 300,
        "pool_size": 3,
        "max_overflow": 2,
        "pool_timeout": 10,
        "connect_args": {"connect_timeout": 10},
    }

if os.environ.get("RENDER") or os.environ.get("FLASK_ENV") == "production":
    app.config["SESSION_COOKIE_SECURE"] = True

# Compress dynamic HTML. WhiteNoise serves /static/ before Flask sees it and
# handles its own encoding, so this mainly targets quiz pages, which inline
# every question and run into the hundreds of KB uncompressed.
app.config["COMPRESS_MIMETYPES"] = [
    "text/html",
    "text/css",
    "text/xml",
    "application/json",
    "application/javascript",
]
app.config["COMPRESS_MIN_SIZE"] = 1024
Compress(app)

app.wsgi_app = WhiteNoise(
    app.wsgi_app,
    root=app.static_folder,
    prefix="static/",
    max_age=7 * 24 * 60 * 60,
    autorefresh=not bool(os.environ.get("RENDER")),
)

db.init_app(app)

AUTO_IMAGE_CATEGORY = os.environ.get("AUTO_IMAGE_CATEGORY", "Anatomy")
STANDARD_IMAGE_PROMPT = "Which anatomical structure is depicted?"
ADMIN_EMAILS = frozenset({
    "y@bymed.be",
    "ybahkani@gmail.com",
})
CORE_ACCESS_EMAILS = ADMIN_EMAILS
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "").strip()
STRIPE_PAYMENTS_ENABLED = os.environ.get("STRIPE_PAYMENTS_ENABLED", "0").strip() == "1"
PAYMENT_PLANS = {
    "three-months": {
        "name": "3 maanden toegang",
        "description": "Volledige toegang tot Radius gedurende 3 maanden.",
        "amount": 3900,
        "display_price": "CHF 39",
        "duration": "3 maanden",
    },
    "six-months": {
        "name": "6 maanden toegang",
        "description": "Volledige toegang tot Radius gedurende 6 maanden.",
        "amount": 6900,
        "display_price": "CHF 69",
        "duration": "6 maanden",
    },
}
ACCOUNT_CLEANUP_EMAILS = frozenset({
    "zwszketn@immenseignite.info",
    "vqnywgut@immenseignite.info",
    "hxrmrynn@immenseignite.info",
})
LANGUAGE_SWITCHER_ENABLED = os.environ.get("ENABLE_LANGUAGE_SWITCHER", "1").strip() == "1"
AUTH_SCHEMA_READY = False
APPOINTMENT_SCHEMA_READY = False
APPOINTMENT_SLOT_MINUTES = 10
APPOINTMENT_WEEKLY_WINDOWS = ({3: (8 * 60, 12 * 60)} if AGENDA_ONLY else {
    1: (18 * 60 + 30, 20 * 60 + 10),
    3: (18 * 60 + 30, 20 * 60 + 10),
    5: (10 * 60, 13 * 60)})
APPOINTMENT_OPENING_HOUR = 8
APPOINTMENT_CLOSING_HOUR = 21
APPOINTMENT_SLOTS_PER_DAY = (
    (APPOINTMENT_CLOSING_HOUR - APPOINTMENT_OPENING_HOUR) * 60
) // APPOINTMENT_SLOT_MINUTES
MAX_PRESCRIPTION_UPLOAD_BYTES = 10 * 1024 * 1024
PRESCRIPTION_FILE_TYPES = {
    ".pdf": ("application/pdf", None),
    ".jpg": ("image/jpeg", "JPEG"),
    ".jpeg": ("image/jpeg", "JPEG"),
    ".png": ("image/png", "PNG"),
    ".webp": ("image/webp", "WEBP"),
}
ULTRASOUND_APPOINTMENT_GROUPS = (
    ("Buik en urinewegen", (
        "Echografie abdomen volledig",
        "Echografie bovenbuik (lever, galblaas, pancreas, milt)",
        "Echografie nieren en blaas",
        "Echografie lies / hernia",
        "Echografie bekken",
        "Echografie scrotum / testis",
    )),
    ("Hals en oppervlakkige structuren", (
        "Echografie hals en schildklier",
        "Echografie speekselklieren",
        "Echografie lymfeklieren",
        "Echografie weke delen / palpabele zwelling",
    )),
    ("Bewegingsapparaat", (
        "Echografie schouder",
        "Echografie elleboog, pols of hand",
        "Echografie heup of knie",
        "Echografie enkel of voet",
        "Echografie spier of pees",
    )),
    ("Borsten en bloedvaten", (
        "Echografie borst(en)",
        "Doppler-echografie venen benen",
        "Doppler-echografie arteriën benen",
        "Doppler-echografie halsslagaders",
    )),
    ("Overig", (
        "Andere echografie (te preciseren)",
    )),
)
ULTRASOUND_APPOINTMENT_TYPES = frozenset(
    appointment_type
    for _, appointment_types in ULTRASOUND_APPOINTMENT_GROUPS
    for appointment_type in appointment_types
)
ULTRASOUND_APPOINTMENT_LABELS_FR = {
    "Buik en urinewegen": "Abdomen et voies urinaires",
    "Echografie abdomen volledig": "Échographie abdominale complète",
    "Echografie bovenbuik (lever, galblaas, pancreas, milt)": "Échographie de l'abdomen supérieur (foie, vésicule biliaire, pancréas, rate)",
    "Echografie nieren en blaas": "Échographie des reins et de la vessie",
    "Echografie lies / hernia": "Échographie inguinale / recherche de hernie",
    "Echografie bekken": "Échographie pelvienne",
    "Echografie scrotum / testis": "Échographie scrotale / testiculaire",
    "Hals en oppervlakkige structuren": "Cou et structures superficielles",
    "Echografie hals en schildklier": "Échographie cervicale et thyroïdienne",
    "Echografie speekselklieren": "Échographie des glandes salivaires",
    "Echografie lymfeklieren": "Échographie ganglionnaire",
    "Echografie weke delen / palpabele zwelling": "Échographie des parties molles / masse palpable",
    "Bewegingsapparaat": "Appareil locomoteur",
    "Echografie schouder": "Échographie de l'épaule",
    "Echografie elleboog, pols of hand": "Échographie du coude, du poignet ou de la main",
    "Echografie heup of knie": "Échographie de la hanche ou du genou",
    "Echografie enkel of voet": "Échographie de la cheville ou du pied",
    "Echografie spier of pees": "Échographie musculaire ou tendineuse",
    "Borsten en bloedvaten": "Seins et vaisseaux sanguins",
    "Echografie borst(en)": "Échographie mammaire",
    "Doppler-echografie venen benen": "Écho-Doppler veineux des membres inférieurs",
    "Doppler-echografie arteriën benen": "Écho-Doppler artériel des membres inférieurs",
    "Doppler-echografie halsslagaders": "Écho-Doppler des artères carotides",
    "Overig": "Autre",
    "Andere echografie (te preciseren)": "Autre échographie (à préciser)",
}
ANATOMY_CATEGORY = "Anatomy"
ANATOMY_SUBGROUPS = {
    "msk": {
        "label": "MSK",
        "description": "Musculoskeletal anatomy",
    },
    "genito-urinary": {
        "label": "Genito-Urinary",
        "description": "Genito-urinary anatomy",
    },
    "head-and-neck": {
        "label": "Head and Neck",
        "description": "Head and neck anatomy",
    },
    "cardiothoracic": {
        "label": "Cardiothoracic",
        "description": "Cardiothoracic anatomy",
    },
    "gastrointestinal": {
        "label": "Gastrointestinal",
        "description": "Gastrointestinal anatomy",
    },
    "mixed": {
        "label": "Mixed",
        "description": "Randomized from all anatomy groups",
    },
}
MAX_QUIZ_QUESTIONS = 50
ANATOMY_RUNTIME_FOLDER_CATEGORIES = {
    "GU": "Anatomy - Genito-Urinary",
    "HN": "Anatomy - Head and Neck",
}
QUIZ_MODES = {
    "test": {
        "label": "Test Phase",
        "description": "Show the correct answer after each saved question.",
    },
    "exam": {
        "label": "Exam Phase",
        "description": "Auto-move to the next question after saving and show a timer.",
    },
}
QUIZ_POOLS = {
    "all": {
        "label": "All questions",
        "description": "A balanced random selection from this anatomy section.",
    },
    "due": {
        "label": "Smart review",
        "description": "Questions that are ready for another repetition.",
    },
    "incorrect": {
        "label": "Previously incorrect",
        "description": "Focus on questions you answered incorrectly before.",
    },
    "unseen": {
        "label": "Unseen questions",
        "description": "Only questions you have not answered yet.",
    },
    "marked": {
        "label": "Marked questions",
        "description": "Build a quiz from questions you saved for later.",
    },
}
STUDY_FORMATS = {"mcq", "flashcard"}
FLASHCARD_RATINGS = {
    "very_difficult": {
        "label": "Very difficult",
        "review_days": 0,
    },
    "difficult": {
        "label": "Difficult",
        "review_days": 1,
    },
    "easy": {
        "label": "Easy",
        "review_days": 4,
    },
    "very_easy": {
        "label": "Very easy",
        "review_days": 10,
    },
}
DISABLED_CATEGORIES = {"physics"}
ANATOMY_PUBLIC_URL = os.environ.get("ANATOMY_PUBLIC_URL", "https://bymed.be/")
CORE_PUBLIC_URL = os.environ.get("CORE_PUBLIC_URL", "https://core.bymed.be/core")
LABRALIS_CASE = {
    "id": "case01",
    "label": "LABRALIS beta case 01",
    "filename": "case01__sequelen-van-posterieure-glenohumerale-luxatie-klein-reversed-hill-sachs-letsel-en-reversed-bony-bankart-letsel.nii.gz",
    "diagnosis": "Sequelen van posterieure glenohumerale luxatie: Klein reversed Hill-Sachs-letsel en reversed bony Bankart-letsel.",
    "volume_url": "/static/core/labralis/case01__sequelen-van-posterieure-glenohumerale-luxatie-klein-reversed-hill-sachs-letsel-en-reversed-bony-bankart-letsel.nii.gz",
    "prompt_nl": "Bekijk de scrollbare CT-schouderarthro en formuleer de meest waarschijnlijke diagnose.",
    "prompt_en": "Review the scrollable CT shoulder arthrogram and formulate the most likely diagnosis.",
    "volume_cache_key": "labralis-20260810-2",
    "processing_stats": (
        ("Origineel DICOM", "~113 MB"),
        ("Na 2,5 mm webverwerking", "3,5 MB"),
        ("Reductiefactor", "~33x"),
        ("Coupedikte", "0,31 mm -> 2,5 mm"),
        ("Instellingsgegevens", "verwijderd"),
    ),
}
LABRALIS_ACCEPTED_ANSWERS = (
    LABRALIS_CASE["diagnosis"],
    "Reversed Hill-Sachs-letsel en reversed bony Bankart-letsel na posterieure glenohumerale luxatie",
    "Sequelen posterieure schouderluxatie met reversed Hill-Sachs en reversed bony Bankart",
)
LABRALIS_REQUIRED_TERMS = (
    ("posterieure", "posterior"),
    ("luxatie", "dislocation"),
    ("reversed hill sachs", "reverse hill sachs"),
    ("bony bankart", "bankart"),
)
SITE_OFFLINE = os.environ.get("PUBLIC_SITE_MODE", "active").strip().lower() == "offline"
# Shown on the maintenance page. MAINTENANCE_UNTIL is free text (e.g. "9 aug, 18:00");
# leave it unset to omit the "expected back online" line entirely.
MAINTENANCE_SUPPORT_EMAIL = os.environ.get("MAINTENANCE_SUPPORT_EMAIL", "y@bymed.be").strip()
MAINTENANCE_UNTIL = os.environ.get("MAINTENANCE_UNTIL", "").strip()


# -------------------------
# Login setup
# -------------------------

login_manager = LoginManager()
login_manager.login_view = "login"
login_manager.init_app(app)


@app.before_request
def route_core_domain():
    # A cached form or direct POST must not bypass the public closure. Serve
    # this notice before database/auth work so it remains available during moves.
    if request.endpoint in {"public_agenda", "public_agenda_hold", "public_agenda_draft", "public_book_appointment"} and not app.config["APPOINTMENT_BOOKING_ENABLED"]:
        if request.endpoint == "public_agenda":
            return render_template("agenda_closed.html", practice_name=PRACTICE_NAME,
                practice_short_name=PRACTICE_SHORT_NAME, closure_message=PUBLIC_CLOSURE_MESSAGE)
        return jsonify(ok=False,error=PUBLIC_CLOSURE_MESSAGE),423
    if AGENDA_ONLY:
        allowed=(request.path in {"/", "/login", "/logout", "/health", "/admin", "/robots.txt", "/sitemap.xml", "/echographies"}
            or request.path.startswith(("/static/", "/agenda", "/admin/appointments", "/auth/google/")))
        if not allowed:
            abort(404)
    if SITE_OFFLINE and request.endpoint != "health" and not request.path.startswith("/static/"):
        return render_template(
            "maintenance.html",
            support_email=MAINTENANCE_SUPPORT_EMAIL,
            maintenance_until=MAINTENANCE_UNTIL,
        ), 503
    if AGENDA_ONLY and request.endpoint in {"wirc_robots", "wirc_sitemap"}:
        return None
    ensure_auth_schema_ready()
    if reception.secretary():
        ensure_appointment_schema()
        return reception.guard_session()
    if AGENDA_ONLY and request.path in {"/", "/admin"}:
        if request.path == "/" and not current_user.is_authenticated and app.config["APPOINTMENT_BOOKING_ENABLED"]:
            return redirect(url_for("public_agenda"), code=301)
        return redirect(url_for("admin_appointments" if current_user.is_authenticated and user_has_admin_access(current_user) else "public_agenda"))
    if current_user.is_authenticated:
        sync_user_admin_flag(current_user)
        if request.path == "/core" or request.path.startswith("/core/"):
            if not user_has_core_access(current_user):
                abort(403)
    hostname = request.host.split(":", 1)[0].lower()
    if hostname == "core.bymed.be" and request.path == "/":
        return redirect(url_for("core_home"))
    return None


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/switch-product/<product_key>")
@login_required
def switch_product(product_key):
    destinations = {
        "anatomy": ANATOMY_PUBLIC_URL,
        "core": CORE_PUBLIC_URL,
    }
    destination = destinations.get(product_key)
    if not destination:
        abort(404)
    if product_key == "core" and not user_has_core_access(current_user):
        abort(403)
    # Reissue the current signed session for .bymed.be before moving to the
    # other product subdomain. This also upgrades existing host-only cookies.
    session.modified = True
    response = redirect(destination)
    response.delete_cookie(app.config["SESSION_COOKIE_NAME"], path="/")
    return response


@login_manager.user_loader
def load_user(user_id):
    try:
        return db.session.get(User, int(user_id))
    except:
        return None


# -------------------------
# Helpers
# -------------------------

def normalize_correct(q: dict) -> list[str]:
    correct = q["Correct"] if isinstance(q["Correct"], list) else [q["Correct"]]
    return sorted([(c or "").strip().upper() for c in correct if c])


def get_default_correct_choice(seed: str | None) -> str:
    letters = ["A", "B", "C", "D"]
    normalized_seed = (seed or "").strip()
    if not normalized_seed:
        return "A"
    index = sum(ord(char) for char in normalized_seed) % len(letters)
    return letters[index]


def normalize_text_answer(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip()).casefold()


def capitalize_initial(value: str) -> str:
    value = (value or "").strip()
    for index, character in enumerate(value):
        if character.isalpha():
            return value[:index] + character.upper() + value[index + 1:]
    return value


@lru_cache(maxsize=4096)
def optimized_image_url(image_url: str | None) -> str | None:
    """Use the build-time WebP derivative when it exists, otherwise keep the source."""
    if not image_url or not image_url.startswith("/static/images/"):
        return image_url

    relative_path = image_url.removeprefix("/static/images/")
    optimized_path = os.path.join(
        app.static_folder,
        "optimized_images",
        f"{relative_path}.webp",
    )
    if not os.path.isfile(optimized_path):
        return image_url

    return f"/static/optimized_images/{relative_path}.webp"


def normalize_category(s: str) -> str:
    return (s or "").strip().lower()


def get_current_language() -> str:
    if AGENDA_ONLY:
        return "fr"
    if request.endpoint in {"public_agenda", "public_agenda_hold", "public_book_appointment",
                            "admin_appointments", "admin_book_appointment", "admin_cancel_appointment"}:
        return "fr"
    if not LANGUAGE_SWITCHER_ENABLED:
        return "nl"
    language = (session.get("language") or DEFAULT_LANGUAGE).strip().lower()
    return language if language in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE


def tr(text: str) -> str:
    return translate_ui(text, get_current_language())


def l10n(nl, en, fr):
    return {
        "nl": nl,
        "fr": fr,
    }.get(get_current_language(), en)


def localize_quiz_title(title: str) -> str:
    title = (title or "").replace("CORE Radiology", "CORE Radius")
    title = title.replace("Rady", "Radius")
    language = get_current_language()
    if language not in {"nl", "fr"}:
        return title

    if language == "nl":
        for section in get_core_sections():
            english_label = section.get("label")
            dutch_label = section.get("label_nl")
            if english_label and dutch_label:
                title = title.replace(english_label, dutch_label)

    replacements = ({
        "Anatomy - MSK": "Anatomie - MSK",
        "Anatomy - Genito-Urinary": "Anatomie - Urogenitaal",
        "Anatomy - Head and Neck": "Anatomie - Hoofd en hals",
        "Anatomy - Cardiothoracic": "Anatomie - Cardiothoracaal",
        "Anatomy - Gastrointestinal": "Anatomie - Gastro-intestinaal",
        "Anatomy - Mixed": "Anatomie - Gemengd",
        "Anatomy": "Anatomie",
    } if language == "nl" else {
        "Anatomy - MSK": "Anatomie - MSK",
        "Anatomy - Genito-Urinary": "Anatomie - Urogénital",
        "Anatomy - Head and Neck": "Anatomie - Tête et cou",
        "Anatomy - Cardiothoracic": "Anatomie - Cardiothoracique",
        "Anatomy - Gastrointestinal": "Anatomie - Gastro-intestinal",
        "Anatomy - Mixed": "Anatomie - Mixte",
        "Anatomy": "Anatomie",
    })
    return replacements.get(title, translate_ui(title, language))


def localize_question_for_display(question: dict) -> dict:
    localized = dict(question)
    language = get_current_language()
    if (
        language not in {"nl", "fr"}
        or not is_anatomy_category_name(question.get("Category"))
    ):
        return localized

    prompt = question.get("Vraag") or ""
    localized["Vraag"] = (
        question.get(f"Vraag_{language}")
        or translate_ui(prompt, language)
    )
    for key in ("A", "B", "C", "D"):
        localized[key] = latinize_anatomy_term(question.get(key) or "", language=language)
    if question.get("structure_title"):
        localized["structure_title"] = latinize_anatomy_term(
            question["structure_title"],
            language=language,
        )
    return localized


def localize_quiz_results(results: list[dict]) -> list[dict]:
    language = get_current_language()
    if language not in {"nl", "fr"}:
        return results

    localized_results = []
    for result in results:
        localized = dict(result)
        localized["Vraag"] = translate_ui(result.get("Vraag") or "", language)
        flashcard_rating = normalize_flashcard_rating(result.get("flashcard_rating"))
        if flashcard_rating:
            rating_labels = {
                "nl": {
                    "very_difficult": "Zeer moeilijk",
                    "difficult": "Moeilijk",
                    "easy": "Gemakkelijk",
                    "very_easy": "Zeer gemakkelijk",
                },
                "fr": {
                    "very_difficult": "Très difficile",
                    "difficult": "Difficile",
                    "easy": "Facile",
                    "very_easy": "Très facile",
                },
            }
            localized["user"] = [rating_labels[language][flashcard_rating]]
        if is_anatomy_category_name(result.get("Category")):
            localized["correct_texts"] = [
                latinize_anatomy_term(answer, language=language)
                for answer in result.get("correct_texts", [])
            ]
            localized["options"] = {
                key: latinize_anatomy_term(value, language=language)
                for key, value in result.get("options", {}).items()
            }
        localized_results.append(localized)
    return localized_results


@app.context_processor
def inject_language_helpers():
    return {
        "language": get_current_language(),
        "language_switcher_enabled": LANGUAGE_SWITCHER_ENABLED,
        "tr": tr,
        "l10n": l10n,
        "localize_quiz_title": localize_quiz_title,
        "asset_version": app.config["STATIC_ASSET_VERSION"],
        "can_access_core": user_has_core_access(current_user),
        "agenda_only": AGENDA_ONLY, "secretary": reception.secretary(),
        "practice_name": PRACTICE_NAME,
        "practice_short_name": PRACTICE_SHORT_NAME,
        "practice_english_name": PRACTICE_ENGLISH_NAME,
        "practice_address": practice_address(),
        "appointment_phone": APPOINTMENT_PHONE,
        "appointment_phone_uri": APPOINTMENT_PHONE_URI,
        "booking_start_date": BOOKING_START_DATE,
        "agenda_app_asset_version": os.stat(os.path.join(app.static_folder, 'agenda_app.css')).st_mtime_ns,
        "invoice_asset_version": max(os.stat(os.path.join(app.static_folder,name)).st_mtime_ns for name in ('internal_invoices.js','internal_invoices.css','desk.css','desk.js','internal_reporting.js','internal_agenda.js','internal_billing.js')),
    }


def normalize_anatomy_subgroup(subgroup: str | None) -> str:
    return normalize_category(subgroup).replace("_", "-").replace(" ", "-")


def is_anatomy_category_name(category: str | None) -> bool:
    cat_norm = normalize_category(category)
    return cat_norm == normalize_category(ANATOMY_CATEGORY) or cat_norm.startswith("anatomy -")


def get_anatomy_subgroup_for_category(category: str | None) -> str | None:
    cat_norm = normalize_category(category)

    if cat_norm == normalize_category(ANATOMY_CATEGORY):
        return "msk"

    if not is_anatomy_category_name(category):
        return None

    if "musculoskeletal" in cat_norm or "msk" in cat_norm:
        return "msk"
    if "genito" in cat_norm or "urinary" in cat_norm:
        return "genito-urinary"
    if "head" in cat_norm and "neck" in cat_norm:
        return "head-and-neck"
    if "cardiothoracic" in cat_norm or "cardio thoracic" in cat_norm:
        return "cardiothoracic"
    if "gastrointestinal" in cat_norm or "gastro intestinal" in cat_norm:
        return "gastrointestinal"

    return None


def get_runtime_image_category_for_path(path: str) -> str:
    images_root = os.path.abspath(os.path.join(app.root_path, "static/images"))
    absolute_path = os.path.abspath(path)
    relative_path = os.path.relpath(absolute_path, images_root)
    first_part = relative_path.split(os.sep, 1)[0]

    if first_part in ANATOMY_RUNTIME_FOLDER_CATEGORIES:
        return ANATOMY_RUNTIME_FOLDER_CATEGORIES[first_part]

    return ANATOMY_CATEGORY


def get_quiz_display_title(category: str, subgroup: str | None = None) -> str:
    if normalize_category(category) != normalize_category(ANATOMY_CATEGORY):
        return category

    subgroup_key = normalize_anatomy_subgroup(subgroup)
    subgroup_meta = ANATOMY_SUBGROUPS.get(subgroup_key)
    if subgroup_meta:
        return f"{ANATOMY_CATEGORY} - {subgroup_meta['label']}"

    return ANATOMY_CATEGORY


def is_admin_email(email: str) -> bool:
    return (email or "").strip().lower() in ADMIN_EMAILS


def user_has_core_access(user: User | None) -> bool:
    return bool(
        user
        and user.is_authenticated
        and (getattr(user, "email", "") or "").strip().lower() in CORE_ACCESS_EMAILS
    )


def user_has_admin_access(user: User | None) -> bool:
    return bool(user and user.is_authenticated and is_admin_email(getattr(user, "email", "")))


def sync_user_admin_flag(user: User | None) -> bool:
    if not user:
        return False

    should_be_admin = is_admin_email(user.email)
    if user.is_admin != should_be_admin:
        user.is_admin = should_be_admin
        db.session.commit()
        return True

    return False


def enforce_admin_accounts():
    normalized_email = func.lower(func.trim(User.email))
    promoted = (
        User.query
        .filter(
            normalized_email.in_(ADMIN_EMAILS),
            User.is_admin.is_not(True),
        )
        .update({User.is_admin: True}, synchronize_session=False)
    )
    demoted = (
        User.query
        .filter(
            normalized_email.notin_(ADMIN_EMAILS),
            User.is_admin.is_(True),
        )
        .update({User.is_admin: False}, synchronize_session=False)
    )

    if promoted or demoted:
        db.session.commit()


def ensure_quiz_attempt_schema():
    inspector = inspect(db.engine)
    if "quiz_attempt" not in inspector.get_table_names():
        return

    column_names = {column["name"] for column in inspector.get_columns("quiz_attempt")}
    statements = []
    if "quiz_mode" not in column_names:
        statements.append("ALTER TABLE quiz_attempt ADD COLUMN quiz_mode VARCHAR(20) NOT NULL DEFAULT 'test'")
    if "study_format" not in column_names:
        statements.append("ALTER TABLE quiz_attempt ADD COLUMN study_format VARCHAR(20) NOT NULL DEFAULT 'mcq'")
    if "results_json" not in column_names:
        statements.append("ALTER TABLE quiz_attempt ADD COLUMN results_json TEXT")
    if "duration_seconds" not in column_names:
        statements.append("ALTER TABLE quiz_attempt ADD COLUMN duration_seconds INTEGER")

    for statement in statements:
        db.session.execute(text(statement))

    if statements:
        db.session.commit()


def ensure_user_profile_schema():
    inspector = inspect(db.engine)
    user_table_name = User.__table__.name

    if user_table_name not in inspector.get_table_names():
        return

    column_names = {column["name"] for column in inspector.get_columns(user_table_name)}
    statements = []

    if "name" not in column_names:
        statements.append('ALTER TABLE "user" ADD COLUMN name VARCHAR(255)')
    if "university" not in column_names:
        statements.append('ALTER TABLE "user" ADD COLUMN university VARCHAR(255)')
    if "daily_question_goal" not in column_names:
        statements.append('ALTER TABLE "user" ADD COLUMN daily_question_goal INTEGER NOT NULL DEFAULT 20')
    if "created_at" not in column_names:
        statements.append('ALTER TABLE "user" ADD COLUMN created_at TIMESTAMP')
    if "last_login_at" not in column_names:
        statements.append('ALTER TABLE "user" ADD COLUMN last_login_at TIMESTAMP')

    for statement in statements:
        db.session.execute(text(statement))

    if statements:
        db.session.execute(text(
            'UPDATE "user" SET created_at = CURRENT_TIMESTAMP WHERE created_at IS NULL'
        ))
        db.session.commit()


def ensure_login_event_schema():
    """Create the additive login-history table when a first login needs it."""
    if "login_event" not in inspect(db.engine).get_table_names():
        LoginEvent.__table__.create(bind=db.engine, checkfirst=True)


def ensure_appointment_schema() -> None:
    """Create the standalone appointment table before its admin module is used."""
    global APPOINTMENT_SCHEMA_READY
    if APPOINTMENT_SCHEMA_READY:
        return

    inspector = inspect(db.engine)
    AppointmentHold.__table__.create(bind=db.engine, checkfirst=True)
    AppointmentSlotOverride.__table__.create(bind=db.engine, checkfirst=True)
    AppointmentBookingSettings.__table__.create(bind=db.engine, checkfirst=True)
    AppointmentMoveReceipt.__table__.create(bind=db.engine, checkfirst=True)
    AppointmentTrash.__table__.create(bind=db.engine, checkfirst=True)
    AppointmentReport.__table__.create(bind=db.engine, checkfirst=True)
    AppointmentPatientDetails.__table__.create(bind=db.engine, checkfirst=True)
    HistoricalDossier.__table__.create(bind=db.engine, checkfirst=True)
    HistoricalDocument.__table__.create(bind=db.engine, checkfirst=True)
    InternalRegisterExclusion.__table__.create(bind=db.engine, checkfirst=True)
    for table_name in ("appointment_patient_details", "historical_dossier"):
        if "billing_code" not in {column["name"] for column in inspect(db.engine).get_columns(table_name)}:
            db.session.execute(text(f"ALTER TABLE {table_name} ADD COLUMN billing_code VARCHAR(6) NOT NULL DEFAULT ''"))
    db.session.commit()
    GmailConnection.__table__.create(bind=db.engine, checkfirst=True)
    if AGENDA_ONLY:
        BookingAlertSettings.__table__.create(bind=db.engine, checkfirst=True)
        BookingAlert.__table__.create(bind=db.engine, checkfirst=True)
        PatientConfirmation.__table__.create(bind=db.engine, checkfirst=True)
        GoogleCalendarConnection.__table__.create(bind=db.engine, checkfirst=True)
        GoogleCalendarEvent.__table__.create(bind=db.engine, checkfirst=True)
    for model in (InvoiceSettings,PatientInvoice,InvoiceSequence,InvoiceDelivery,ReceptionGrant,BillingEvent,InvoiceDocumentArchive):
        model.__table__.create(bind=db.engine,checkfirst=True)
    hold_columns = {column["name"] for column in inspect(db.engine).get_columns("appointment_hold")}
    hold_binary_type = "BYTEA" if db.engine.dialect.name == "postgresql" else "BLOB"
    for name, kind in (("draft_data", "TEXT"), ("prescription_filename", "VARCHAR(255)"),
                       ("prescription_mimetype", "VARCHAR(120)"), ("prescription_data", hold_binary_type)):
        if name not in hold_columns:
            db.session.execute(text(f"ALTER TABLE appointment_hold ADD COLUMN {name} {kind}"))
    db.session.commit()
    if "appointment" not in inspector.get_table_names():
        Appointment.__table__.create(bind=db.engine, checkfirst=True)
        APPOINTMENT_SCHEMA_READY = True
        return

    column_names = {column["name"] for column in inspector.get_columns("appointment")}
    binary_type = "BYTEA" if db.engine.dialect.name == "postgresql" else "BLOB"
    statements = []
    if "prescription_filename" not in column_names:
        statements.append("ALTER TABLE appointment ADD COLUMN prescription_filename VARCHAR(255)")
    if "prescription_mimetype" not in column_names:
        statements.append("ALTER TABLE appointment ADD COLUMN prescription_mimetype VARCHAR(120)")
    if "prescription_data" not in column_names:
        statements.append(f"ALTER TABLE appointment ADD COLUMN prescription_data {binary_type}")
    appointment_financial_columns = {
        "referring_doctor": "VARCHAR(255)",
        "insurance_status": "VARCHAR(16)",
        "duration_minutes": "INTEGER NOT NULL DEFAULT 15",
        "inami_code": "VARCHAR(12)",
        "inami_consult_code": "VARCHAR(12)",
        "inami_n_value": "VARCHAR(20)",
        "inami_exam_reimbursement_cents": "INTEGER",
        "inami_exam_patient_share_cents": "INTEGER",
        "inami_exam_total_cents": "INTEGER",
        "inami_consult_reimbursement_cents": "INTEGER",
        "inami_consult_patient_share_cents": "INTEGER",
        "inami_consult_total_cents": "INTEGER",
        "inami_invoice_total_cents": "INTEGER",
        "inami_tariff_effective_date": "VARCHAR(10)",
    }
    for column_name, column_type in appointment_financial_columns.items():
        if column_name not in column_names:
            statements.append(
                f"ALTER TABLE appointment ADD COLUMN {column_name} {column_type}"
            )

    for statement in statements:
        db.session.execute(text(statement))
    if statements:
        db.session.commit()
    db.session.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_appointment_inami_code "
        "ON appointment (inami_code)"
    ))
    db.session.commit()
    APPOINTMENT_SCHEMA_READY = True


def ensure_auth_schema_ready() -> None:
    """Apply the small additive auth migration before protected requests."""
    global AUTH_SCHEMA_READY
    if AUTH_SCHEMA_READY:
        return
    ensure_user_profile_schema()
    ensure_login_event_schema()
    enforce_admin_accounts()
    AUTH_SCHEMA_READY = True


def record_login_event(user: User) -> None:
    ensure_login_event_schema()
    db.session.add(LoginEvent(user_id=user.id))
    db.session.commit()


def ensure_question_progress_schema():
    inspector = inspect(db.engine)
    if "question_progress" not in inspector.get_table_names():
        return

    column_names = {column["name"] for column in inspector.get_columns("question_progress")}
    statements = []
    if "flashcard_rating" not in column_names:
        statements.append("ALTER TABLE question_progress ADD COLUMN flashcard_rating VARCHAR(24)")
    if "flashcard_times_seen" not in column_names:
        statements.append("ALTER TABLE question_progress ADD COLUMN flashcard_times_seen INTEGER NOT NULL DEFAULT 0")
    if "flashcard_rated_at" not in column_names:
        statements.append("ALTER TABLE question_progress ADD COLUMN flashcard_rated_at TIMESTAMP")

    for statement in statements:
        db.session.execute(text(statement))

    if statements:
        db.session.commit()


def ensure_performance_indexes():
    statements = (
        "CREATE INDEX IF NOT EXISTS ix_question_category ON question (category)",
        "CREATE INDEX IF NOT EXISTS ix_quiz_attempt_user_created "
        "ON quiz_attempt (user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS ix_quiz_attempt_user_format_created "
        "ON quiz_attempt (user_id, study_format, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS ix_quiz_attempt_user_category_format_created "
        "ON quiz_attempt (user_id, category, study_format, created_at DESC)",
    )
    for statement in statements:
        db.session.execute(text(statement))
    db.session.commit()


def is_placeholder_option(value: str) -> bool:
    return (value or "").strip().upper() in {"A", "B", "C", "D", "OPTION A", "OPTION B", "OPTION C", "OPTION D"}


def use_compact_answer_buttons(q: dict) -> bool:
    if not q.get("image_url"):
        return False

    option_values = [q.get("A"), q.get("B"), q.get("C"), q.get("D")]
    return all(is_placeholder_option(value or "") for value in option_values)


def get_image_display_title(image_url: str | None) -> str | None:
    if not image_url:
        return None

    filename = os.path.basename(image_url)
    if not filename:
        return None

    return build_structure_title(filename)


def db_question_to_dict(q: Question) -> dict:
    return {
        "ID": q.qid,
        "Category": q.category,
        "Vraag": q.text,
        "A": q.a,
        "B": q.b,
        "C": q.c,
        "D": q.d,
        "Correct": [q.correct],
        "image_url": q.image_url,
        "structure_title": get_image_display_title(q.image_url),
        "compact_options": use_compact_answer_buttons({
            "A": q.a,
            "B": q.b,
            "C": q.c,
            "D": q.d,
            "image_url": q.image_url,
        }),
    }


def get_correct_answer_texts(q: dict) -> list[str]:
    if get_current_language() == "nl" and q.get("Correct_nl"):
        return [str(value).strip() for value in q["Correct_nl"] if str(value).strip()]

    if q.get("structure_title"):
        return [q["structure_title"]]

    correct_keys = normalize_correct(q)
    answers = []

    if correct_keys == ["T"]:
        for key in ["A", "B", "C", "D"]:
            option_text = (q.get(key) or "").strip()
            if option_text:
                answers.append(option_text)
        return answers

    for key in correct_keys:
        if len(key) == 1 and key in {"A", "B", "C", "D"}:
            option_text = (q.get(key) or "").strip()
            if option_text:
                answers.append(option_text)
        elif key:
            answers.append(key)

    return answers


def get_display_answer_option(q: dict, key: str) -> str:
    option_text = (q.get(key) or "").strip()

    if key == "A" and q.get("structure_title") and use_compact_answer_buttons(q):
        return q["structure_title"]

    return option_text


def get_effective_correct_choice(q: dict) -> str:
    normalized_correct = normalize_correct(q)
    if normalized_correct and normalized_correct[0] in {"A", "B", "C", "D"}:
        if q.get("structure_title") and use_compact_answer_buttons(q):
            return get_default_correct_choice(q.get("ID") or q.get("image_url"))
        return normalized_correct[0]

    return get_default_correct_choice(q.get("ID") or q.get("image_url"))


def get_effective_answer_options(q: dict) -> dict[str, str]:
    if q.get("structure_title") and use_compact_answer_buttons(q):
        correct_choice = get_effective_correct_choice(q)
        return {
            "A": capitalize_initial(q["structure_title"]) if correct_choice == "A" else "",
            "B": capitalize_initial(q["structure_title"]) if correct_choice == "B" else "",
            "C": capitalize_initial(q["structure_title"]) if correct_choice == "C" else "",
            "D": capitalize_initial(q["structure_title"]) if correct_choice == "D" else "",
        }

    return {
        "A": capitalize_initial(get_display_answer_option(q, "A")),
        "B": capitalize_initial(get_display_answer_option(q, "B")),
        "C": capitalize_initial(get_display_answer_option(q, "C")),
        "D": capitalize_initial(get_display_answer_option(q, "D")),
    }


def merge_question_lists(*question_lists: list[dict]) -> list[dict]:
    merged = []
    seen_keys = set()

    for question_list in question_lists:
        for question in question_list:
            dedupe_key = question.get("image_url") or question.get("ID")
            if not dedupe_key or dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)
            normalized_question = dict(question)
            for image_key in ("image_url", "answer_image_url"):
                normalized_question[image_key] = optimized_image_url(
                    normalized_question.get(image_key)
                )
            for image_key in ("image_urls", "answer_image_urls"):
                normalized_question[image_key] = [
                    optimized_image_url(image_url)
                    for image_url in normalized_question.get(image_key, [])
                ]
            for answer_key in ("A", "B", "C", "D"):
                normalized_question[answer_key] = capitalize_initial(
                    normalized_question.get(answer_key, "")
                )
            normalized_question["Correct"] = [
                (
                    answer
                    if len((answer or "").strip()) == 1
                    and (answer or "").strip().upper() in {"A", "B", "C", "D", "T"}
                    else capitalize_initial(answer)
                )
                for answer in normalized_question.get("Correct", [])
            ]
            merged.append(normalized_question)

    return merged


def apply_static_question_override(question: dict) -> dict:
    qid = (question.get("ID") or "").strip()
    override = STATIC_QUESTION_OVERRIDES.get(qid)
    if not override:
        return dict(question)

    merged = dict(question)
    merged.update(override)
    return merged


def get_categories() -> list[str]:
    cached_categories = getattr(g, "_categories", None)
    if cached_categories is not None:
        return cached_categories

    cats = set()
    has_anatomy = False

    for (c,) in db.session.query(Question.category).distinct().all():
        if c:
            if is_anatomy_category_name(c):
                has_anatomy = True
            else:
                cats.add(c.strip())

    for q in questions:
        category = (apply_static_question_override(q).get("Category") or "").strip()
        if not category:
            continue
        if is_anatomy_category_name(category):
            has_anatomy = True
        else:
            cats.add(category)

    if build_runtime_image_questions(AUTO_IMAGE_CATEGORY):
        has_anatomy = True

    if has_anatomy:
        cats.add(ANATOMY_CATEGORY)

    result = sorted(category for category in cats if normalize_category(category) not in DISABLED_CATEGORIES)
    g._categories = result
    return result


def get_questions_for_category(category: str, subgroup: str | None = None) -> list[dict]:
    cat_norm = normalize_category(category)

    if cat_norm == normalize_category(ANATOMY_CATEGORY):
        return get_questions_for_anatomy_subgroup(subgroup)

    db_qs = (
        Question.query
        .filter(func.lower(func.trim(Question.category)) == cat_norm)
        .all()
    )

    db_questions = [db_question_to_dict(q) for q in db_qs]
    runtime_image_questions = build_runtime_image_questions(category)
    static_questions = [
        apply_static_question_override(q)
        for q in questions
        if normalize_category(apply_static_question_override(q).get("Category")) == cat_norm
    ]

    return merge_question_lists(db_questions, runtime_image_questions, static_questions)


def get_all_anatomy_questions() -> list[dict]:
    cached_questions = getattr(g, "_all_anatomy_questions", None)
    if cached_questions is not None:
        return cached_questions

    db_qs = (
        Question.query
        .filter(func.lower(func.trim(Question.category)).like("anatomy%"))
        .all()
    )
    db_questions = [
        db_question_to_dict(q)
        for q in db_qs
        if is_anatomy_category_name(q.category)
    ]
    static_questions = [
        apply_static_question_override(q)
        for q in questions
        if is_anatomy_category_name(apply_static_question_override(q).get("Category"))
    ]
    runtime_image_questions = build_runtime_image_questions(ANATOMY_CATEGORY)
    cardiothoracic_questions = load_cardiothoracic_questions()
    gastrointestinal_questions = load_gastrointestinal_anatomy_questions()

    result = merge_question_lists(
        db_questions,
        static_questions,
        runtime_image_questions,
        cardiothoracic_questions,
        gastrointestinal_questions,
    )
    g._all_anatomy_questions = result
    return result


def get_questions_for_anatomy_subgroup(subgroup: str | None) -> list[dict]:
    subgroup_key = normalize_anatomy_subgroup(subgroup)
    if subgroup_key not in ANATOMY_SUBGROUPS:
        return []

    anatomy_questions = get_all_anatomy_questions()

    if subgroup_key == "mixed":
        return anatomy_questions

    return [
        question for question in anatomy_questions
        if get_anatomy_subgroup_for_category(question.get("Category")) == subgroup_key
    ]


def get_anatomy_subgroup_cards(
    anatomy_questions: list[dict] | None = None,
) -> list[dict]:
    cards = []
    if anatomy_questions is None:
        anatomy_questions = get_all_anatomy_questions()

    for key, meta in ANATOMY_SUBGROUPS.items():
        count = (
            len(anatomy_questions)
            if key == "mixed"
            else sum(
                1 for question in anatomy_questions
                if get_anatomy_subgroup_for_category(question.get("Category")) == key
            )
        )
        cards.append({
            "key": key,
            "label": meta["label"],
            "description": meta["description"],
            "count": count,
        })

    return cards


def get_question_key(question: dict) -> str:
    return (
        question.get("question_key")
        or question.get("image_url")
        or question.get("ID")
        or ""
    ).strip()


def normalize_quiz_pool(pool: str | None) -> str:
    pool_key = normalize_category(pool)
    return pool_key if pool_key in QUIZ_POOLS else "all"


def normalize_study_format(study_format: str | None) -> str:
    value = normalize_category(study_format)
    return value if value in STUDY_FORMATS else "mcq"


def normalize_flashcard_rating(rating: str | None) -> str | None:
    value = (rating or "").strip().lower().replace("-", "_").replace(" ", "_")
    return value if value in FLASHCARD_RATINGS else None


def normalize_flashcard_rating_filters(ratings) -> tuple[str, ...]:
    """Return a stable, duplicate-free selection of Anki rating buckets."""
    if isinstance(ratings, str):
        ratings = [ratings]
    normalized = {
        rating_key
        for rating in (ratings or [])
        if (rating_key := normalize_flashcard_rating(rating))
    }
    return tuple(
        rating_key
        for rating_key in FLASHCARD_RATINGS
        if rating_key in normalized
    )


def get_user_progress_by_key(user_id: int) -> dict[str, QuestionProgress]:
    return {
        progress.question_key: progress
        for progress in QuestionProgress.query.filter_by(user_id=user_id).all()
    }


def filter_questions_for_pool(
    question_list: list[dict],
    user_id: int,
    pool: str | None,
    progress_by_key: dict[str, QuestionProgress] | None = None,
) -> list[dict]:
    pool_key = normalize_quiz_pool(pool)
    if pool_key == "all":
        return list(question_list)

    if progress_by_key is None:
        progress_by_key = get_user_progress_by_key(user_id)
    now = datetime.utcnow()
    filtered = []

    for question in question_list:
        progress = progress_by_key.get(get_question_key(question))
        total_seen = (
            (progress.times_seen or 0) + (progress.flashcard_times_seen or 0)
            if progress else 0
        )
        if pool_key == "unseen" and total_seen == 0:
            filtered.append(question)
        elif pool_key == "incorrect" and progress and progress.times_seen > progress.times_correct:
            filtered.append(question)
        elif pool_key == "marked" and progress and progress.is_marked:
            filtered.append(question)
        elif (
            pool_key == "due"
            and progress
            and total_seen > 0
            and progress.next_review_at
            and progress.next_review_at <= now
        ):
            filtered.append(question)

    return filtered


def filter_questions_for_flashcard_rating(
    question_list: list[dict],
    user_id: int,
    rating: str | None,
    progress_by_key: dict[str, QuestionProgress] | None = None,
) -> list[dict]:
    rating_key = normalize_flashcard_rating(rating)
    if not rating_key:
        return list(question_list)
    if progress_by_key is None:
        progress_by_key = get_user_progress_by_key(user_id)
    return [
        question for question in question_list
        if progress_by_key.get(get_question_key(question))
        and progress_by_key[get_question_key(question)].flashcard_rating == rating_key
    ]


def filter_questions_for_flashcard_ratings(
    question_list: list[dict],
    user_id: int,
    ratings,
    progress_by_key: dict[str, QuestionProgress] | None = None,
) -> list[dict]:
    """Combine selected personal flashcard buckets into one review session."""
    rating_keys = normalize_flashcard_rating_filters(ratings)
    if not rating_keys:
        return list(question_list)
    if progress_by_key is None:
        progress_by_key = get_user_progress_by_key(user_id)
    return [
        question for question in question_list
        if (
            progress := progress_by_key.get(get_question_key(question))
        ) and progress.flashcard_rating in rating_keys
    ]


def get_flashcard_rating_counts(
    question_list: list[dict],
    user_id: int,
    progress_by_key: dict[str, QuestionProgress] | None = None,
) -> dict[str, int]:
    if progress_by_key is None:
        progress_by_key = get_user_progress_by_key(user_id)
    counts = {rating: 0 for rating in FLASHCARD_RATINGS}
    for question in question_list:
        progress = progress_by_key.get(get_question_key(question))
        if progress and progress.flashcard_rating in counts:
            counts[progress.flashcard_rating] += 1
    return counts


def get_quiz_pool_counts(
    question_list: list[dict],
    user_id: int,
    progress_by_key: dict[str, QuestionProgress] | None = None,
) -> dict[str, int]:
    if progress_by_key is None:
        progress_by_key = get_user_progress_by_key(user_id)
    counts = {pool_key: 0 for pool_key in QUIZ_POOLS}
    counts["all"] = len(question_list)
    now = datetime.utcnow()

    for question in question_list:
        progress = progress_by_key.get(get_question_key(question))
        total_seen = (
            (progress.times_seen or 0) + (progress.flashcard_times_seen or 0)
            if progress else 0
        )
        if total_seen == 0:
            counts["unseen"] += 1
        if progress and progress.times_seen > progress.times_correct:
            counts["incorrect"] += 1
        if progress and progress.is_marked:
            counts["marked"] += 1
        if (
            progress
            and total_seen > 0
            and progress.next_review_at
            and progress.next_review_at <= now
        ):
            counts["due"] += 1

    return counts


def get_learning_dashboard(
    user_id: int,
    all_questions: list[dict] | None = None,
    progress_by_key: dict[str, QuestionProgress] | None = None,
) -> dict:
    if all_questions is None:
        all_questions = get_all_anatomy_questions()
    if progress_by_key is None:
        progress_by_key = get_user_progress_by_key(user_id)
    current_question_keys = {get_question_key(question) for question in all_questions}
    now = datetime.utcnow()
    seen = [
        progress for key, progress in progress_by_key.items()
        if key in current_question_keys
        and ((progress.times_seen or 0) + (progress.flashcard_times_seen or 0)) > 0
    ]
    due = [
        progress for progress in seen
        if progress.next_review_at and progress.next_review_at <= now
    ]
    mastered = [
        progress for progress in seen
        if (
            (
                progress.times_seen > 0
                and progress.correct_streak >= 3
                and progress.times_correct / progress.times_seen >= 0.8
            )
            or progress.flashcard_rating == "very_easy"
        )
    ]

    subgroup_stats = []
    for subgroup_key in (
        "msk",
        "genito-urinary",
        "head-and-neck",
        "cardiothoracic",
        "gastrointestinal",
    ):
        questions_in_subgroup = [
            question for question in all_questions
            if get_anatomy_subgroup_for_category(question.get("Category")) == subgroup_key
        ]
        progress_rows = [
            progress_by_key[get_question_key(question)]
            for question in questions_in_subgroup
            if get_question_key(question) in progress_by_key
            and (
                (progress_by_key[get_question_key(question)].times_seen or 0)
                + (progress_by_key[get_question_key(question)].flashcard_times_seen or 0)
            ) > 0
        ]
        answered = sum(progress.times_seen for progress in progress_rows)
        correct = sum(progress.times_correct for progress in progress_rows)
        subgroup_stats.append({
            "key": subgroup_key,
            "label": ANATOMY_SUBGROUPS[subgroup_key]["label"],
            "total": len(questions_in_subgroup),
            "seen": len(progress_rows),
            "accuracy": round(correct / answered * 100) if answered else None,
            "coverage": round(len(progress_rows) / len(questions_in_subgroup) * 100)
            if questions_in_subgroup else 0,
        })

    return {
        "total": len(all_questions),
        "seen": len(seen),
        "unseen": max(0, len(all_questions) - len(seen)),
        "due": len(due),
        "marked": sum(
            1 for key, progress in progress_by_key.items()
            if key in current_question_keys and progress.is_marked
        ),
        "mastered": len(mastered),
        "coverage": round(len(seen) / len(all_questions) * 100) if all_questions else 0,
        "subgroups": subgroup_stats,
    }


def get_active_quiz_summary() -> dict | None:
    order = session.get("order") or []
    category = session.get("category")
    subgroup = session.get("subgroup")
    if not order or normalize_category(category) != normalize_category(ANATOMY_CATEGORY):
        return None

    subgroup_meta = ANATOMY_SUBGROUPS.get(normalize_anatomy_subgroup(subgroup))
    title = get_quiz_display_title(category, subgroup)
    study_format = normalize_study_format(session.get("study_format"))
    resume_endpoint = "flashcards" if study_format == "flashcard" else "quiz"
    return {
        "title": title,
        "count": len(order),
        "mode": normalize_quiz_mode(session.get("quiz_mode")),
        "pool": normalize_quiz_pool(session.get("quiz_pool")),
        "study_format": study_format,
        "subgroup_label": subgroup_meta["label"] if subgroup_meta else ANATOMY_CATEGORY,
        "resume_url": url_for(
            resume_endpoint,
            category=category,
            subgroup=subgroup,
            resume="1",
        ),
    }


def get_active_core_session() -> dict | None:
    order = session.get("order") or []
    if (
        not order
        or normalize_category(session.get("category")) != "core radiology"
        or normalize_study_format(session.get("study_format")) != "flashcard"
    ):
        return None
    section = get_core_section(session.get("subgroup"))
    if not section:
        return None
    return {
        "count": len(order),
        "section": section,
        "resume_url": url_for(
            "core_study",
            section_key=section["key"],
            resume="1",
        ),
    }


def get_question_limit(requested_count: str | int | None, available_count: int) -> int:
    try:
        count = int(requested_count or 0)
    except (TypeError, ValueError):
        count = 0

    if available_count <= 0:
        return 0

    if count <= 0:
        count = min(MAX_QUIZ_QUESTIONS, available_count)

    return max(1, min(count, MAX_QUIZ_QUESTIONS, available_count))


def get_category_question_count(category: str) -> int:
    if normalize_category(category) == normalize_category(ANATOMY_CATEGORY):
        return len(get_all_anatomy_questions())
    return len(get_questions_for_category(category))


def get_category_icon(category: str) -> str:
    icon_map = {
        "anatomy": "AN",
        "cardiology": "CD",
        "respiratory": "RS",
        "pathology": "PT",
        "pharmacology": "PH",
        "physiology": "FY",
        "microbiology": "MB",
        "biochemistry": "BC",
    }
    return icon_map.get(normalize_category(category), "MC")


def build_home_category_cards(
    categories: list[str],
    anatomy_questions: list[dict] | None = None,
) -> list[dict]:
    difficulty_by_category = {
        "anatomy": "Mixed Difficulty",
        "physiology": "Intermediate",
        "pharmacology": "Intermediate",
        "pathology": "Intermediate",
        "microbiology": "Beginner",
        "biochemistry": "Beginner",
    }

    cards = []
    for category in categories:
        if normalize_category(category) != normalize_category(ANATOMY_CATEGORY):
            continue
        cards.append({
            "name": category,
            "icon": get_category_icon(category),
            "count": (
                len(anatomy_questions)
                if anatomy_questions is not None
                else get_category_question_count(category)
            ),
            "difficulty": difficulty_by_category.get(normalize_category(category), "Mixed Difficulty"),
            "description": f"Practice MCQs in {category}",
            "available": True,
        })
    return cards


def normalize_quiz_mode(mode: str | None) -> str:
    mode_key = normalize_category(mode)
    return mode_key if mode_key in QUIZ_MODES else "test"


def get_all_questions() -> list[dict]:
    cached_questions = getattr(g, "_all_questions", None)
    if cached_questions is not None:
        return cached_questions

    db_questions = [db_question_to_dict(q) for q in Question.query.all()]
    static_questions = list(questions)
    runtime_image_questions = build_runtime_image_questions(ANATOMY_CATEGORY)
    cardiothoracic_questions = load_cardiothoracic_questions()
    gastrointestinal_questions = load_gastrointestinal_anatomy_questions()
    result = merge_question_lists(
        db_questions,
        static_questions,
        runtime_image_questions,
        cardiothoracic_questions,
        gastrointestinal_questions,
    )
    g._all_questions = result
    return result


def get_questions_by_ids(question_ids: list[str]) -> list[dict]:
    questions_by_id = {q["ID"]: q for q in get_all_questions()}
    selected = []

    for qid in question_ids:
        question = questions_by_id.get(qid)
        if question:
            selected.append(question)

    return selected


def get_runtime_image_database_rows() -> list[dict]:
    rows = []

    for question in build_runtime_image_questions(ANATOMY_CATEGORY):
        image_url = question.get("image_url") or ""
        relative_path = image_url.removeprefix("/static/") if image_url.startswith("/static/") else image_url
        rows.append({
            "qid": question.get("ID", ""),
            "filename": os.path.basename(relative_path),
            "relative_path": relative_path,
            "category": question.get("Category", ""),
        })

    return rows


def get_question_overview_rows() -> list[dict]:
    rows = []

    for question in get_all_questions():
        image_url = question.get("image_url") or ""
        correct_choice = get_effective_correct_choice(question)
        effective_answers = get_effective_answer_options(question)
        rows.append({
            "qid": question.get("ID", ""),
            "category": question.get("Category", ""),
            "text": question.get("Vraag", ""),
            "filename": os.path.basename(image_url) if image_url else "",
            "image_url": image_url,
            "answer_a": effective_answers["A"],
            "answer_b": effective_answers["B"],
            "answer_c": effective_answers["C"],
            "answer_d": effective_answers["D"],
            "correct_choice": correct_choice,
        })

    return sorted(rows, key=lambda row: extract_qid_number(row["qid"]) if row["qid"] else 0)


def get_admin_question_form_data(qid: str | None = None, image_url: str | None = None, category: str | None = None) -> dict:
    form_data = {
        "qid": "",
        "category": "",
        "text": STANDARD_IMAGE_PROMPT,
        "a": "",
        "b": "",
        "c": "",
        "d": "",
        "image_url": "",
        "existing_image_url": "",
        "correct_choice": "A",
    }

    db_question = None
    if qid:
        db_question = Question.query.filter_by(qid=qid).first()

    if db_question is None and image_url and category:
        db_question = Question.query.filter_by(image_url=image_url, category=category).first()

    if db_question:
        form_data.update({
            "qid": db_question.qid,
            "category": db_question.category,
            "text": db_question.text,
            "a": db_question.a,
            "b": db_question.b,
            "c": db_question.c,
            "d": db_question.d,
            "image_url": db_question.image_url or "",
            "existing_image_url": db_question.image_url or "",
            "correct_choice": db_question.correct if db_question.correct in {"A", "B", "C", "D"} else get_default_correct_choice(db_question.qid or db_question.image_url),
        })
        return form_data

    if qid or image_url:
        for question in get_all_questions():
            question_image_url = question.get("image_url") or ""
            if qid and question.get("ID") != qid:
                continue
            if image_url and question_image_url != image_url:
                continue
            if category and (question.get("Category") or "") != category:
                continue

            effective_answers = get_effective_answer_options(question)
            form_data.update({
                "qid": question.get("ID", ""),
                "category": question.get("Category", ""),
                "text": question.get("Vraag", STANDARD_IMAGE_PROMPT),
                "a": effective_answers["A"],
                "b": effective_answers["B"],
                "c": effective_answers["C"],
                "d": effective_answers["D"],
                "image_url": question_image_url,
                "existing_image_url": question_image_url,
                "correct_choice": get_effective_correct_choice(question),
            })
            break

    return form_data


def serialize_question_ids(question_ids: list[str]) -> str:
    return json.dumps(question_ids)


def parse_question_ids(raw_value: str | None) -> list[str]:
    try:
        parsed = json.loads(raw_value or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        return []

    if not isinstance(parsed, list):
        return []

    return [str(item).strip() for item in parsed if str(item).strip()]


def save_quiz_attempt(
    *,
    user_id: int,
    category: str,
    subgroup: str | None,
    quiz_mode: str,
    title: str,
    score: int,
    total_questions: int,
    question_ids: list[str],
    results: list[dict] | None = None,
    duration_seconds: int | None = None,
    study_format: str = "mcq",
) -> QuizAttempt:
    attempt = QuizAttempt(
        user_id=user_id,
        category=category,
        subgroup=subgroup,
        quiz_mode=normalize_quiz_mode(quiz_mode),
        study_format=normalize_study_format(study_format),
        title=title,
        score=score,
        total_questions=total_questions,
        question_ids_json=serialize_question_ids(question_ids),
        results_json=json.dumps(results, ensure_ascii=True) if results else None,
        duration_seconds=duration_seconds,
    )
    db.session.add(attempt)
    db.session.commit()
    return attempt


def get_attempt_stat_rows(user_id: int):
    return (
        db.session.query(
            QuizAttempt.id,
            QuizAttempt.title,
            QuizAttempt.created_at,
            QuizAttempt.study_format,
            QuizAttempt.score,
            QuizAttempt.total_questions,
        )
        .filter(QuizAttempt.user_id == user_id)
        .order_by(QuizAttempt.created_at.desc())
        .all()
    )


def calculate_quiz_stats(attempts) -> tuple[int, int | None, int]:
    total_quizzes = len(attempts)
    if not attempts:
        return 0, None, 0

    mcq_attempts = [
        attempt for attempt in attempts
        if normalize_study_format(getattr(attempt, "study_format", "mcq")) == "mcq"
    ]
    total_answered = sum(attempt.total_questions for attempt in mcq_attempts)
    total_correct = sum(attempt.score for attempt in mcq_attempts)
    accuracy = round((total_correct / total_answered) * 100) if total_answered else None

    attempt_days = sorted({attempt.created_at.date() for attempt in attempts}, reverse=True)
    streak_days = 0
    current_day = datetime.utcnow().date()

    for day in attempt_days:
        if day == current_day:
            streak_days += 1
            current_day -= timedelta(days=1)
        elif streak_days == 0 and day == current_day - timedelta(days=1):
            streak_days += 1
            current_day = day - timedelta(days=1)
        else:
            break

    return total_quizzes, accuracy, streak_days


def get_user_quiz_stats(user_id: int) -> tuple[int, int | None, int]:
    return calculate_quiz_stats(get_attempt_stat_rows(user_id))


def get_home_attempt_data(user_id: int) -> tuple[int, int | None, int, object | None, dict]:
    attempts = get_attempt_stat_rows(user_id)
    total_quizzes, accuracy, streak_days = calculate_quiz_stats(attempts)
    mcq_attempts = [
        attempt for attempt in attempts
        if normalize_study_format(attempt.study_format) == "mcq"
    ]
    trend = [
        {
            "percent": round(attempt.score / attempt.total_questions * 100)
            if attempt.total_questions else 0,
            "label": attempt.created_at.strftime("%d/%m"),
        }
        for attempt in reversed(mcq_attempts[:8])
    ]
    today = datetime.utcnow().date()
    completed_today = sum(
        attempt.total_questions
        for attempt in attempts
        if attempt.created_at.date() == today
    )
    goal = max(5, min(int(current_user.daily_question_goal or 20), 100))
    activity = {
        "trend": trend,
        "completed_today": completed_today,
        "daily_goal": goal,
        "goal_percent": min(round(completed_today / goal * 100), 100),
    }
    return (
        total_quizzes,
        accuracy,
        streak_days,
        attempts[0] if attempts else None,
        activity,
    )


def build_attempt_summary(attempt: QuizAttempt) -> dict:
    percent = round((attempt.score / attempt.total_questions) * 100) if attempt.total_questions else 0
    rating_counts = {rating: 0 for rating in FLASHCARD_RATINGS}
    for result in get_attempt_results(attempt):
        rating = normalize_flashcard_rating(result.get("flashcard_rating"))
        if rating:
            rating_counts[rating] += 1
    return {
        "id": attempt.id,
        "title": localize_quiz_title(attempt.title),
        "category": attempt.category,
        "quiz_mode": normalize_quiz_mode(getattr(attempt, "quiz_mode", "test")),
        "study_format": normalize_study_format(getattr(attempt, "study_format", "mcq")),
        "score": attempt.score,
        "total_questions": attempt.total_questions,
        "percent": percent,
        "duration_seconds": getattr(attempt, "duration_seconds", None),
        "rating_counts": rating_counts,
        "created_at": attempt.created_at,
    }


def get_attempt_results(attempt: QuizAttempt) -> list[dict]:
    try:
        parsed = json.loads(getattr(attempt, "results_json", None) or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    return parsed if isinstance(parsed, list) else []


def get_submission_duration(form_data) -> int | None:
    try:
        duration = int(form_data.get("duration_seconds") or 0)
    except (TypeError, ValueError):
        return None
    return min(max(duration, 0), 24 * 60 * 60) or None


def get_dashboard_activity(user_id: int) -> dict:
    attempts = (
        QuizAttempt.query
        .filter_by(user_id=user_id, study_format="mcq")
        .order_by(QuizAttempt.created_at.desc())
        .limit(8)
        .all()
    )
    trend = [
        {
            "percent": round(attempt.score / attempt.total_questions * 100)
            if attempt.total_questions else 0,
            "label": attempt.created_at.strftime("%d/%m"),
        }
        for attempt in reversed(attempts)
    ]
    today_start = datetime.combine(datetime.utcnow().date(), datetime.min.time())
    completed_today = (
        db.session.query(func.coalesce(func.sum(QuizAttempt.total_questions), 0))
        .filter(
            QuizAttempt.user_id == user_id,
            QuizAttempt.created_at >= today_start,
        )
        .scalar()
        or 0
    )
    goal = max(5, min(int(current_user.daily_question_goal or 20), 100))
    return {
        "trend": trend,
        "completed_today": completed_today,
        "daily_goal": goal,
        "goal_percent": min(round(completed_today / goal * 100), 100),
    }


def get_core_dashboard(user_id: int) -> dict:
    sections = [
        section for section in get_core_sections()
        if not section.get("is_beta_demo")
    ]
    all_questions = [
        question
        for section in sections
        for question in load_core_section(section["key"])
    ]
    progress_by_key = get_user_progress_by_key(user_id)
    now = datetime.utcnow()
    section_rows = []

    for section in sections:
        questions = load_core_section(section["key"])
        progress_rows = [
            progress_by_key[get_question_key(question)]
            for question in questions
            if get_question_key(question) in progress_by_key
        ]
        seen = [
            progress for progress in progress_rows
            if (progress.flashcard_times_seen or 0) > 0
        ]
        section_rows.append({
            **section,
            "total": len(questions),
            "seen": len(seen),
            "coverage": round(len(seen) / len(questions) * 100) if questions else 0,
            "mastered": sum(1 for progress in seen if progress.flashcard_rating == "very_easy"),
        })

    relevant_progress = [
        progress_by_key[get_question_key(question)]
        for question in all_questions
        if get_question_key(question) in progress_by_key
    ]
    seen_progress = [
        progress for progress in relevant_progress
        if (progress.flashcard_times_seen or 0) > 0
    ]
    latest_attempt_row = (
        db.session.query(
            QuizAttempt,
            func.count(QuizAttempt.id).over().label("session_count"),
        )
        .filter_by(user_id=user_id, category="CORE Radiology", study_format="flashcard")
        .order_by(QuizAttempt.created_at.desc())
        .first()
    )
    last_attempt = latest_attempt_row[0] if latest_attempt_row else None
    session_count = latest_attempt_row.session_count if latest_attempt_row else 0
    rating_counts = {rating: 0 for rating in FLASHCARD_RATINGS}
    for progress in relevant_progress:
        if progress.flashcard_rating in rating_counts:
            rating_counts[progress.flashcard_rating] += 1

    return {
        "sections": section_rows,
        "total": sum(section["display_count"] for section in sections),
        "seen": len(seen_progress),
        "coverage": round(len(seen_progress) / len(all_questions) * 100) if all_questions else 0,
        "mastered": sum(
            1 for progress in seen_progress
            if progress.flashcard_rating == "very_easy"
        ),
        "due": sum(
            1 for progress in seen_progress
            if progress.next_review_at and progress.next_review_at <= now
        ),
        "rating_counts": rating_counts,
        "session_count": session_count,
        "last_attempt": build_attempt_summary(last_attempt) if last_attempt else None,
    }


def get_core_pool_counts(
    question_list: list[dict],
    user_id: int,
    progress_by_key: dict[str, QuestionProgress] | None = None,
) -> dict[str, int]:
    if progress_by_key is None:
        progress_by_key = get_user_progress_by_key(user_id)
    counts = {
        "all": len(question_list),
        "unseen": len(filter_questions_for_pool(
            question_list, user_id, "unseen", progress_by_key
        )),
        "due": len(filter_questions_for_pool(
            question_list, user_id, "due", progress_by_key
        )),
    }
    counts.update(get_flashcard_rating_counts(question_list, user_id, progress_by_key))
    return counts


def grade_quiz_submission(order: list[str], selected_by_id: dict[str, dict], form_data) -> tuple[list[dict], int]:
    results = []
    score = 0

    for qid in order:
        q = selected_by_id.get(qid)
        if not q:
            continue

        correct = normalize_correct(q)
        correct_texts = get_correct_answer_texts(q)
        user_text = (form_data.get(f"ans_{qid}") or "").strip()
        user_answers = [user_text] if user_text else []

        normalized_user = normalize_text_answer(user_text)
        normalized_correct_texts = {normalize_text_answer(text) for text in correct_texts if text}
        normalized_correct_keys = {normalize_text_answer(value) for value in correct}

        is_correct = bool(
            normalized_user and (
                normalized_user in normalized_correct_texts
                or normalized_user in normalized_correct_keys
            )
        )

        if is_correct:
            score += 1

        results.append({
            "ID": q["ID"],
            "question_key": get_question_key(q),
            "Category": q.get("Category", ""),
            "Vraag": q["Vraag"],
            "user": user_answers,
            "correct": correct,
            "correct_texts": correct_texts,
            "is_correct": is_correct,
            "options": {
                "A": q["A"],
                "B": q["B"],
                "C": q["C"],
                "D": q["D"],
            },
        })

    return results, score


def record_question_results(user_id: int, results: list[dict], subgroup: str | None) -> None:
    now = datetime.utcnow()
    keys = [result["question_key"] for result in results if result.get("question_key")]
    existing = {
        progress.question_key: progress
        for progress in QuestionProgress.query.filter(
            QuestionProgress.user_id == user_id,
            QuestionProgress.question_key.in_(keys),
        ).all()
    } if keys else {}

    for result in results:
        question_key = result.get("question_key")
        if not question_key:
            continue

        progress = existing.get(question_key)
        if progress is None:
            progress = QuestionProgress(user_id=user_id, question_key=question_key)
            db.session.add(progress)
            existing[question_key] = progress

        progress.subgroup = (
            normalize_anatomy_subgroup(subgroup)
            if subgroup
            else get_anatomy_subgroup_for_category(result.get("Category"))
        )
        progress.times_seen = (progress.times_seen or 0) + 1
        progress.last_answered_at = now
        progress.last_was_correct = bool(result["is_correct"])

        if result["is_correct"]:
            progress.times_correct = (progress.times_correct or 0) + 1
            progress.correct_streak = (progress.correct_streak or 0) + 1
            review_days = 2 if progress.correct_streak == 1 else 7 if progress.correct_streak == 2 else 21 if progress.correct_streak == 3 else 45
        else:
            progress.correct_streak = 0
            review_days = 1

        progress.next_review_at = now + timedelta(days=review_days)

    db.session.commit()


def record_flashcard_rating(
    user_id: int,
    question: dict,
    rating: str,
    subgroup: str | None,
) -> QuestionProgress:
    rating_key = normalize_flashcard_rating(rating)
    if not rating_key:
        raise ValueError("Invalid flashcard rating.")

    question_key = get_question_key(question)
    progress = QuestionProgress.query.filter_by(
        user_id=user_id,
        question_key=question_key,
    ).first()
    if progress is None:
        progress = QuestionProgress(user_id=user_id, question_key=question_key)
        db.session.add(progress)

    now = datetime.utcnow()
    if normalize_category(question.get("Category")) == "core radiology":
        progress.subgroup = (subgroup or question.get("core_section") or "").strip()
    else:
        actual_subgroup = get_anatomy_subgroup_for_category(question.get("Category"))
        progress.subgroup = (
            actual_subgroup
            if normalize_anatomy_subgroup(subgroup) == "mixed"
            else normalize_anatomy_subgroup(subgroup) if subgroup else actual_subgroup
        )
    progress.flashcard_rating = rating_key
    progress.flashcard_times_seen = (progress.flashcard_times_seen or 0) + 1
    progress.flashcard_rated_at = now
    progress.last_answered_at = now
    review_days = FLASHCARD_RATINGS[rating_key]["review_days"]
    progress.next_review_at = (
        now + timedelta(minutes=10)
        if rating_key == "very_difficult"
        else now + timedelta(days=review_days)
    )
    db.session.commit()
    return progress


def build_flashcard_results(
    order: list[str],
    selected_by_id: dict[str, dict],
    ratings_by_id: dict[str, str],
) -> tuple[list[dict], int, dict[str, int]]:
    results = []
    counts = {rating: 0 for rating in FLASHCARD_RATINGS}
    score = 0
    for qid in order:
        question = selected_by_id.get(qid)
        rating = normalize_flashcard_rating(ratings_by_id.get(qid))
        if not question or not rating:
            continue
        counts[rating] += 1
        is_confident = rating in {"easy", "very_easy"}
        if is_confident:
            score += 1
        results.append({
            "ID": qid,
            "question_key": get_question_key(question),
            "Category": question.get("Category", ""),
            "Vraag": question["Vraag"],
            "user": [FLASHCARD_RATINGS[rating]["label"]],
            "correct": normalize_correct(question),
            "correct_texts": get_correct_answer_texts(question),
            "is_correct": is_confident,
            "flashcard_rating": rating,
            "image_url": question.get("image_url"),
            "answer_image_url": question.get("answer_image_url"),
            "case_label": question.get("case_label"),
            "options": {
                "A": question["A"],
                "B": question["B"],
                "C": question["C"],
                "D": question["D"],
            },
        })
    return results, score, counts


def clear_active_quiz_session() -> None:
    for key in (
        "order", "category", "subgroup", "question_limit", "quiz_mode",
        "quiz_pool", "quiz_run_id", "study_format", "flashcard_rating_filter",
    ):
        session.pop(key, None)


def render_quiz_page(
    *,
    display_title: str,
    selected: list[dict],
    order: list[str],
    back_url: str,
    quiz_mode: str,
    form_action: str | None = None,
    initial_qid: str | None = None,
):
    display_questions = [localize_question_for_display(q) for q in selected]
    questions_by_id = {q["ID"]: q for q in display_questions}
    correct_feedback_by_id = {
        qid: {
            "texts": get_correct_answer_texts(question),
            "keys": normalize_correct(question),
        }
        for qid, question in questions_by_id.items()
    }
    progress_by_key = get_user_progress_by_key(current_user.id)
    marked_by_id = {
        qid: bool(
            progress_by_key.get(get_question_key(question))
            and progress_by_key[get_question_key(question)].is_marked
        )
        for qid, question in questions_by_id.items()
    }
    return render_template(
        "quiz.html",
        category=localize_quiz_title(display_title),
        questions_by_id=questions_by_id,
        correct_feedback_by_id=correct_feedback_by_id,
        marked_by_id=marked_by_id,
        order=order,
        back_url=back_url,
        quiz_mode=normalize_quiz_mode(quiz_mode),
        quiz_run_id=session.get("quiz_run_id") or "quiz",
        initial_qid=initial_qid,
        switch_to_flashcard_url=url_for(
            "flashcards",
            category=session.get("category") or ANATOMY_CATEGORY,
            subgroup=session.get("subgroup"),
            resume="1",
        ),
        form_action=form_action,
    )


def extract_qid_number(qid: str) -> int:
    match = re.search(r"(\d+)$", qid or "")
    return int(match.group(1)) if match else 0


def get_next_qid() -> str:
    all_ids = [q.get("ID", "") for q in questions]
    all_ids.extend(qid for (qid,) in db.session.query(Question.qid).all())
    next_number = max((extract_qid_number(qid) for qid in all_ids), default=0) + 1
    return f"Q{next_number:03d}"


def build_structure_title(filename: str) -> str:
    stem = os.path.splitext(filename)[0]
    cleaned = re.sub(r"[_-]+", " ", stem).strip()
    return cleaned or "Imported image question"


def build_upload_subdir(category: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", normalize_category(category)).strip("-")
    return slug or "general"


def save_question_image(file_storage, category: str) -> str:
    upload_root = app.config["UPLOAD_FOLDER"]
    subdir = build_upload_subdir(category)
    target_dir = os.path.join(upload_root, subdir)
    os.makedirs(target_dir, exist_ok=True)

    original_name = secure_filename(file_storage.filename or "")
    if not original_name:
        raise ValueError("Missing filename.")

    name, ext = os.path.splitext(original_name)
    candidate = original_name
    counter = 1

    while os.path.exists(os.path.join(target_dir, candidate)):
        candidate = f"{name}-{counter}{ext}"
        counter += 1

    file_storage.save(os.path.join(target_dir, candidate))
    clear_runtime_question_caches()
    return f"/static/uploads/questions/{subdir}/{candidate}"


def is_supported_image(filename: str) -> bool:
    return os.path.splitext(filename.lower())[1] in {".jpg", ".jpeg", ".png", ".gif", ".webp"}


def list_existing_image_files(folder_path: str) -> list[str]:
    if not folder_path:
        return []

    absolute_folder = os.path.abspath(os.path.join(app.root_path, folder_path))
    static_root = os.path.abspath(app.static_folder)

    if not os.path.isdir(absolute_folder):
        raise ValueError("Folder does not exist.")

    if not absolute_folder.startswith(static_root):
        raise ValueError("Folder must be inside the static directory.")

    return [
        os.path.join(absolute_folder, name)
        for name in sorted(os.listdir(absolute_folder))
        if is_supported_image(name)
    ]


def list_existing_image_choices(folder_path: str = "static/images") -> list[dict[str, str]]:
    choices = []
    for path in list_existing_image_files(folder_path):
        filename = os.path.basename(path)
        relative_path = os.path.relpath(path, app.static_folder).replace(os.sep, "/")
        choices.append({
            "label": build_structure_title(filename),
            "filename": filename,
            "url": f"/static/{relative_path}",
        })
    return choices


@lru_cache(maxsize=4)
def list_runtime_image_files(folder_path: str = "static/images") -> list[str]:
    if not folder_path:
        return []

    absolute_folder = os.path.abspath(os.path.join(app.root_path, folder_path))
    static_root = os.path.abspath(app.static_folder)

    if not os.path.isdir(absolute_folder):
        raise ValueError("Folder does not exist.")

    if not absolute_folder.startswith(static_root):
        raise ValueError("Folder must be inside the static directory.")

    image_paths = []
    for root, _, filenames in os.walk(absolute_folder):
        for filename in sorted(filenames):
            if is_supported_image(filename):
                image_paths.append(os.path.join(root, filename))

    return sorted(image_paths)


@lru_cache(maxsize=4)
def build_runtime_image_questions(category: str) -> list[dict]:
    if normalize_category(category) != normalize_category(AUTO_IMAGE_CATEGORY):
        return []

    image_paths = list_runtime_image_files("static/images")
    generated_questions = []

    for index, path in enumerate(image_paths, start=1):
        filename = os.path.basename(path)
        relative_path = os.path.relpath(path, app.static_folder).replace(os.sep, "/")
        if (
            relative_path.startswith("images/cardiothoracic/")
            or relative_path.startswith("images/GI_")
        ):
            continue
        override = IMAGE_QUESTION_OVERRIDES.get(filename, {})
        answer_a = (override.get("A") or "").strip() or build_structure_title(filename)
        answer_b = (override.get("B") or "").strip()
        answer_c = (override.get("C") or "").strip()
        answer_d = (override.get("D") or "").strip()
        correct_choice = (override.get("Correct") or "").strip().upper()
        if correct_choice not in {"A", "B", "C", "D"}:
            correct_choice = "A"
        generated_questions.append({
            "ID": f"IMG{index:03d}",
            "Category": (override.get("Category") or get_runtime_image_category_for_path(path)).strip() or get_runtime_image_category_for_path(path),
            "Vraag": (override.get("Vraag") or STANDARD_IMAGE_PROMPT).strip() or STANDARD_IMAGE_PROMPT,
            "structure_title": build_structure_title(filename),
            "A": answer_a,
            "B": answer_b,
            "C": answer_c,
            "D": answer_d,
            "Correct": correct_choice,
            "image_url": f"/static/{relative_path}",
            "compact_options": False,
        })

    return generated_questions


def clear_runtime_question_caches() -> None:
    list_runtime_image_files.cache_clear()
    build_runtime_image_questions.cache_clear()


def parse_answer_key(raw_value: str) -> dict[str, str]:
    answer_key = {}

    for line in (raw_value or "").splitlines():
        line = line.strip()
        if not line:
            continue

        if "=" not in line:
            continue

        filename, answer = line.split("=", 1)
        answer = (answer or "").strip().upper()
        if answer in {"A", "B", "C", "D"}:
            answer_key[secure_filename(filename.strip())] = answer

    return answer_key


def desk_required():
    if reception.secretary() and request.endpoint in reception.DESK:
        return None  # The before-request guard checked the current grant.
    return admin_required()


def admin_required():
    if not current_user.is_authenticated:
        return redirect(url_for("login", next=request.path))
    if not user_has_admin_access(current_user):
        abort(403)
    return None


def upsert_question_answer(
    *,
    qid: str,
    category: str,
    text: str,
    image_url: str | None,
    answer_text: str | None = None,
    answer_values: list[str] | None = None,
    correct_choice: str | None = None,
) -> Question:
    values = list((answer_values or [])[:4])
    while len(values) < 4:
        values.append("")

    if answer_text is not None and not values[0]:
        values[0] = answer_text

    normalized_choice = (correct_choice or "").strip().upper()
    if normalized_choice not in {"A", "B", "C", "D"}:
        normalized_choice = "A" if values[0] else "T"

    question = None

    if qid and not qid.startswith("IMG"):
        question = Question.query.filter_by(qid=qid).first()

    if question is None and image_url:
        question = Question.query.filter_by(category=category, image_url=image_url).first()

    if question is None:
        question = Question(
            qid=get_next_qid(),
            category=category,
            text=text or STANDARD_IMAGE_PROMPT,
            image_url=image_url,
            a=values[0],
            b=values[1],
            c=values[2],
            d=values[3],
            correct=normalized_choice,
        )
        db.session.add(question)
    else:
        question.category = category
        question.text = text or question.text or STANDARD_IMAGE_PROMPT
        question.image_url = image_url
        question.a = values[0]
        question.b = values[1]
        question.c = values[2]
        question.d = values[3]
        question.correct = normalized_choice

    db.session.commit()
    return question


def safe_redirect_target(target: str, fallback_endpoint: str = "home") -> str:
    if not target:
        return url_for(fallback_endpoint)

    parsed = urlparse(target)

    if parsed.scheme or parsed.netloc:
        return url_for(fallback_endpoint)

    if not target.startswith("/"):
        return url_for(fallback_endpoint)

    return target


# -------------------------
# Routes
# -------------------------

@app.route("/language/<language_code>")
def set_language(language_code):
    if not LANGUAGE_SWITCHER_ENABLED:
        session["language"] = "nl"
        return redirect(safe_redirect_target(request.args.get("next"), "home").rstrip("?"))

    language_code = (language_code or "").strip().lower()
    if language_code in SUPPORTED_LANGUAGES:
        session["language"] = language_code

    target = safe_redirect_target(request.args.get("next"), "home").rstrip("?")
    separator = "&" if "?" in target else "?"
    target = f"{target}{separator}_lang=1"
    return redirect(target)


@app.route("/", methods=["GET", "POST"])
def home():
    if not current_user.is_authenticated:
        return redirect(url_for("login"))

    anatomy_questions = get_all_anatomy_questions()
    subgroup_cards = get_anatomy_subgroup_cards(anatomy_questions)
    progress_by_key = get_user_progress_by_key(current_user.id)
    categories = get_categories()
    category_cards = build_home_category_cards(categories, anatomy_questions)
    (
        total_quizzes,
        accuracy,
        streak_days,
        last_attempt,
        dashboard_activity,
    ) = get_home_attempt_data(current_user.id)
    learning_dashboard = get_learning_dashboard(
        current_user.id,
        anatomy_questions,
        progress_by_key,
    )
    active_quiz = get_active_quiz_summary()

    if request.method == "POST":
        category = (request.form.get("category") or "").strip()

        if category not in categories:
            return render_template(
                "home.html",
                categories=categories,
                category_cards=category_cards,
                subgroup_cards=subgroup_cards,
                error="Invalid category.",
                total_quizzes=total_quizzes,
                accuracy=accuracy,
                streak_days=streak_days,
                last_attempt=last_attempt,
                learning_dashboard=learning_dashboard,
                dashboard_activity=dashboard_activity,
                active_quiz=active_quiz,
            )

        if normalize_category(category) == normalize_category(ANATOMY_CATEGORY):
            return redirect(url_for("anatomy_sections"))

        return redirect(url_for("quiz", category=category))

    return render_template(
        "home.html",
        categories=categories,
        category_cards=category_cards,
        subgroup_cards=subgroup_cards,
        error=None,
        total_quizzes=total_quizzes,
        accuracy=accuracy,
        streak_days=streak_days,
        last_attempt=last_attempt,
        learning_dashboard=learning_dashboard,
        dashboard_activity=dashboard_activity,
        active_quiz=active_quiz,
    )


@app.route("/anatomy")
@login_required
def anatomy_sections():
    subgroup_cards = get_anatomy_subgroup_cards()
    return render_template("anatomy_sections.html", subgroup_cards=subgroup_cards)


@app.route("/core")
@login_required
def core_home():
    return render_template(
        "core_home.html",
        core_dashboard=get_core_dashboard(current_user.id),
        dashboard_activity=get_dashboard_activity(current_user.id),
        active_core_session=get_active_core_session(),
    )


@app.route("/core/history")
@login_required
def core_history():
    attempts = (
        QuizAttempt.query
        .filter_by(
            user_id=current_user.id,
            category="CORE Radiology",
            study_format="flashcard",
        )
        .order_by(QuizAttempt.created_at.desc())
        .all()
    )
    return render_template(
        "previous_tests.html",
        attempts=[build_attempt_summary(attempt) for attempt in attempts],
        product="core",
        home_url=url_for("core_home"),
    )


def grade_labralis_answer(answer: str) -> bool:
    def normalize_labralis_text(value: str) -> str:
        return normalize_text_answer(re.sub(r"[^0-9a-zA-ZÀ-ÿ]+", " ", value))

    normalized_answer = normalize_labralis_text(answer)
    if not normalized_answer:
        return False

    accepted_answers = {
        normalize_labralis_text(value)
        for value in LABRALIS_ACCEPTED_ANSWERS
    }
    if normalized_answer in accepted_answers:
        return True

    return all(
        any(normalize_labralis_text(term) in normalized_answer for term in group)
        for group in LABRALIS_REQUIRED_TERMS
    )


@app.route("/core/labralis")
@login_required
def core_labralis():
    return render_template(
        "core_labralis.html",
        case=LABRALIS_CASE,
        home_url=url_for("core_home"),
    )


@app.route("/core/labralis/check", methods=["POST"])
@login_required
def check_core_labralis_answer():
    payload = request.get_json(silent=True) or {}
    answer = (payload.get("answer") or "").strip()
    is_correct = grade_labralis_answer(answer)
    return jsonify({
        "ok": True,
        "correct": is_correct,
        "diagnosis": LABRALIS_CASE["diagnosis"],
    })


@app.route("/core/<section_key>")
@login_required
def core_section_setup(section_key):
    section = get_core_section(section_key)
    if not section:
        return redirect(url_for("core_home"))
    if section.get("is_beta_demo"):
        return redirect(url_for("core_labralis"))
    questions = load_core_section(section_key)
    if not questions:
        return render_template("core_empty_section.html", section=section)

    progress_by_key = get_user_progress_by_key(current_user.id)
    pool_counts = get_core_pool_counts(questions, current_user.id, progress_by_key)
    requested_pool = (
        normalize_flashcard_rating(request.args.get("pool"))
        or normalize_category(request.args.get("pool"))
    )
    selected_ratings = normalize_flashcard_rating_filters(request.args.getlist("rating"))
    # Keep older one-bucket retest links working while the setup uses checkboxes.
    if not selected_ratings and requested_pool in FLASHCARD_RATINGS:
        selected_ratings = (requested_pool,)
    selected_pool = requested_pool if requested_pool in {"all", "unseen", "due"} else "all"
    available_count = (
        len(filter_questions_for_flashcard_ratings(
            questions,
            current_user.id,
            selected_ratings,
            progress_by_key,
        ))
        if selected_ratings
        else pool_counts[selected_pool]
    )
    return render_template(
        "core_section_setup.html",
        section=section,
        pool_counts=pool_counts,
        selected_pool=selected_pool,
        selected_ratings=selected_ratings,
        available_count=available_count,
        suggested_count=get_question_limit(request.args.get("count"), available_count),
        max_questions=MAX_QUIZ_QUESTIONS,
        ratings=FLASHCARD_RATINGS,
    )


@app.route("/core/rate", methods=["POST"])
@login_required
def rate_core_flashcard():
    payload = request.get_json(silent=True) or {}
    section_key = (payload.get("subgroup") or "").strip()
    qid = (payload.get("qid") or "").strip()
    rating = normalize_flashcard_rating(payload.get("rating"))
    questions = load_core_section(section_key)
    question = next((item for item in questions if item["ID"] == qid), None)
    if not question or not rating:
        return jsonify({"error": "Invalid CORE flashcard rating."}), 400

    progress = record_flashcard_rating(
        current_user.id,
        question,
        rating,
        section_key,
    )
    return jsonify({
        "ok": True,
        "qid": qid,
        "rating": progress.flashcard_rating,
        "counts": get_flashcard_rating_counts(questions, current_user.id),
    })


@app.route("/core/<section_key>/study", methods=["GET", "POST"])
@login_required
def core_study(section_key):
    section = get_core_section(section_key)
    all_questions = load_core_section(section_key)
    if not section or not all_questions:
        return redirect(url_for("core_home"))
    section_label = (
        section.get("label_nl", section["label"])
        if get_current_language() == "nl"
        else section["label"]
    )

    if request.method == "POST":
        order = [qid for qid in session.get("order", []) if qid]
        selected_by_id = {question["ID"]: question for question in all_questions}
        try:
            ratings_by_id = json.loads(request.form.get("ratings_json") or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            ratings_by_id = {}
        if not isinstance(ratings_by_id, dict):
            ratings_by_id = {}

        results, score, session_rating_counts = build_flashcard_results(
            order,
            selected_by_id,
            ratings_by_id,
        )
        if not order or len(results) != len(order):
            return redirect(url_for(
                "core_study",
                section_key=section_key,
                resume="1",
            ))

        attempt = save_quiz_attempt(
            user_id=current_user.id,
            category="CORE Radiology",
            subgroup=section_key,
            quiz_mode="test",
            study_format="flashcard",
            title=f"CORE Radius - {section_label}",
            score=score,
            total_questions=len(order),
            question_ids=order,
            results=results,
            duration_seconds=get_submission_duration(request.form),
        )
        bucket_counts = get_flashcard_rating_counts(all_questions, current_user.id)
        retest_urls = {
            rating: url_for(
                "core_study",
                section_key=section_key,
                pool=rating,
                count=min(count, MAX_QUIZ_QUESTIONS),
            )
            for rating, count in bucket_counts.items()
            if count
        }
        clear_active_quiz_session()
        return render_template(
            "flashcard_result.html",
            category=f"CORE Radius - {section_label}",
            total=len(order),
            rating_counts=bucket_counts,
            session_rating_counts=session_rating_counts,
            ratings=FLASHCARD_RATINGS,
            attempt_id=attempt.id,
            subgroup=section_key,
            product="core",
            home_url=url_for("core_home"),
            new_session_url=url_for("core_section_setup", section_key=section_key),
            history_url=url_for("core_history"),
            retest_urls=retest_urls,
        )

    requested_pool = (
        normalize_flashcard_rating(request.args.get("pool"))
        or normalize_category(request.args.get("pool"))
    )
    selected_ratings = normalize_flashcard_rating_filters(request.args.getlist("rating"))
    # Old retest URLs use ?pool=very_difficult; retain that route as a one-bucket selection.
    if not selected_ratings and requested_pool in FLASHCARD_RATINGS:
        selected_ratings = (requested_pool,)
    progress_by_key = get_user_progress_by_key(current_user.id)
    if selected_ratings:
        selected = filter_questions_for_flashcard_ratings(
            all_questions,
            current_user.id,
            selected_ratings,
            progress_by_key,
        )
        pool = "ratings:" + ",".join(selected_ratings)
    elif requested_pool in {"due", "unseen"}:
        selected = filter_questions_for_pool(
            all_questions,
            current_user.id,
            requested_pool,
            progress_by_key,
        )
        pool = requested_pool
    else:
        pool = "all"
        selected = list(all_questions)
    if not selected:
        return redirect(url_for("core_section_setup", section_key=section_key))

    preserve_current = (
        request.args.get("resume") == "1" or request.args.get("_lang") == "1"
    ) and (
        session.get("category") == "CORE Radiology"
        and session.get("subgroup") == section_key
        and bool(session.get("order"))
    )
    if preserve_current:
        available_ids = {question["ID"] for question in all_questions}
        order = [qid for qid in session["order"] if qid in available_ids]
    else:
        question_limit = get_question_limit(request.args.get("count"), len(selected))
        if not question_limit:
            return redirect(url_for("core_section_setup", section_key=section_key))
        order = [question["ID"] for question in selected]
        random.shuffle(order)
        order = order[:question_limit]
        session["order"] = order
        session["category"] = "CORE Radiology"
        session["subgroup"] = section_key
        session["question_limit"] = question_limit
        session["quiz_pool"] = pool
        session["quiz_run_id"] = os.urandom(8).hex()

    session["study_format"] = "flashcard"
    questions_by_id = {question["ID"]: question for question in all_questions}
    current_ratings = {
        qid: (
            progress_by_key[get_question_key(questions_by_id[qid])].flashcard_rating
            if get_question_key(questions_by_id[qid]) in progress_by_key
            else None
        )
        for qid in order
    }
    return render_template(
        "flashcards.html",
        category=f"CORE Radius - {section_label}",
        raw_category="CORE Radiology",
        subgroup=section_key,
        questions_by_id=questions_by_id,
        correct_answers_by_id={
            qid: get_correct_answer_texts(questions_by_id[qid]) for qid in order
        },
        order=order,
        current_ratings=current_ratings,
        ratings=FLASHCARD_RATINGS,
        rating_counts=get_flashcard_rating_counts(
            all_questions,
            current_user.id,
            progress_by_key,
        ),
        back_url=url_for("core_section_setup", section_key=section_key),
        quiz_run_id=session.get("quiz_run_id") or "core-flashcards",
        switch_to_mcq_url=None,
        rate_url=url_for("rate_core_flashcard"),
        auto_complete_on_last_rating=True,
        home_url=url_for("core_home"),
        product="core",
        product_name="CORE Radius",
        product_label=section_label,
    )


@app.route("/previous-tests")
@login_required
def previous_tests():
    attempts = (
        QuizAttempt.query
        .filter_by(user_id=current_user.id)
        .order_by(QuizAttempt.created_at.desc())
        .all()
    )
    if not user_has_core_access(current_user):
        attempts = [
            attempt
            for attempt in attempts
            if normalize_category(attempt.category) != "core radiology"
        ]
    attempt_summaries = [build_attempt_summary(attempt) for attempt in attempts]
    return render_template("previous_tests.html", attempts=attempt_summaries)


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    message = None
    error = None

    if request.method == "POST":
        action = (request.form.get("action") or "profile").strip()
        if action == "password":
            current_password = request.form.get("current_password") or ""
            new_password = request.form.get("new_password") or ""
            confirm_password = request.form.get("confirm_password") or ""
            if not current_user.check_password(current_password):
                error = l10n(
                    "Het huidige wachtwoord is niet correct.",
                    "The current password is incorrect.",
                    "Le mot de passe actuel est incorrect.",
                )
            elif len(new_password) < 8:
                error = l10n(
                    "Het nieuwe wachtwoord moet minimaal 8 tekens bevatten.",
                    "The new password must contain at least 8 characters.",
                    "Le nouveau mot de passe doit contenir au moins 8 caractères.",
                )
            elif new_password != confirm_password:
                error = l10n(
                    "De nieuwe wachtwoorden komen niet overeen.",
                    "The new passwords do not match.",
                    "Les nouveaux mots de passe ne correspondent pas.",
                )
            else:
                current_user.set_password(new_password)
                db.session.commit()
                message = l10n(
                    "Wachtwoord veilig bijgewerkt.",
                    "Password updated securely.",
                    "Mot de passe mis à jour en toute sécurité.",
                )
        else:
            name = (request.form.get("name") or "").strip()
            university = (request.form.get("university") or "").strip()
            try:
                daily_goal = int(request.form.get("daily_question_goal") or 20)
            except ValueError:
                daily_goal = 20

            if not name or not university:
                error = l10n(
                    "Naam en universiteit zijn verplicht.",
                    "Name and university are required.",
                    "Le nom et l’université sont obligatoires.",
                )
            elif len(name) > 255 or len(university) > 255:
                error = l10n(
                    "Naam en universiteit mogen maximaal 255 tekens bevatten.",
                    "Name and university may contain at most 255 characters.",
                    "Le nom et l’université ne peuvent pas dépasser 255 caractères.",
                )
            elif not 5 <= daily_goal <= 100:
                error = l10n(
                    "Kies een dagelijks doel tussen 5 en 100 vragen.",
                    "Choose a daily goal between 5 and 100 questions.",
                    "Choisissez un objectif quotidien compris entre 5 et 100 questions.",
                )
            else:
                current_user.name = name
                current_user.university = university
                current_user.daily_question_goal = daily_goal
                db.session.commit()
                message = l10n(
                    "Profiel bijgewerkt.",
                    "Profile updated.",
                    "Profil mis à jour.",
                )

    total_quizzes, accuracy, streak_days = get_user_quiz_stats(current_user.id)
    return render_template(
        "profile.html",
        message=message,
        error=error,
        total_quizzes=total_quizzes,
        accuracy=accuracy,
        streak_days=streak_days,
    )


@app.route("/previous-tests/<int:attempt_id>/report")
@login_required
def attempt_report(attempt_id):
    attempt = QuizAttempt.query.filter_by(id=attempt_id, user_id=current_user.id).first()
    if not attempt:
        abort(404)
    if (
        normalize_category(attempt.category) == "core radiology"
        and not user_has_core_access(current_user)
    ):
        abort(403)
    summary = build_attempt_summary(attempt)
    return render_template(
        "attempt_report.html",
        attempt=attempt,
        summary=summary,
        results=localize_quiz_results(get_attempt_results(attempt)),
    )


@app.route("/stocks")
@login_required
def stocks():
    return render_template("stocks.html")


@app.route("/anatomy/<subgroup>")
@login_required
def anatomy_subgroup_setup(subgroup):
    subgroup_key = normalize_anatomy_subgroup(subgroup)
    subgroup_meta = ANATOMY_SUBGROUPS.get(subgroup_key)
    if not subgroup_meta:
        return redirect(url_for("anatomy_sections"))

    selected = get_questions_for_anatomy_subgroup(subgroup_key)
    progress_by_key = get_user_progress_by_key(current_user.id)
    pool_counts = get_quiz_pool_counts(selected, current_user.id, progress_by_key)
    flashcard_rating_counts = get_flashcard_rating_counts(
        selected,
        current_user.id,
        progress_by_key,
    )
    selected_pool = normalize_quiz_pool(request.args.get("pool"))
    available_count = pool_counts[selected_pool]
    suggested_count = get_question_limit(request.args.get("count"), available_count)
    selected_format = normalize_study_format(request.args.get("format"))

    return render_template(
        "anatomy_quiz_setup.html",
        subgroup_key=subgroup_key,
        subgroup_label=subgroup_meta["label"],
        subgroup_description=subgroup_meta["description"],
        available_count=available_count,
        max_quiz_questions=MAX_QUIZ_QUESTIONS,
        suggested_count=suggested_count,
        quiz_modes=QUIZ_MODES,
        selected_mode=normalize_quiz_mode(request.args.get("mode")),
        quiz_pools=QUIZ_POOLS,
        pool_counts=pool_counts,
        selected_pool=selected_pool,
        selected_format=selected_format,
        flashcard_ratings=FLASHCARD_RATINGS,
        flashcard_rating_counts=flashcard_rating_counts,
    )


@app.route("/questions/mark", methods=["POST"])
@login_required
def toggle_question_mark():
    payload = request.get_json(silent=True) or {}
    question_key = (payload.get("question_key") or "").strip()
    valid_keys = {get_question_key(question) for question in get_all_anatomy_questions()}
    if not question_key or question_key not in valid_keys:
        return jsonify({"error": "Invalid question."}), 400

    progress = QuestionProgress.query.filter_by(
        user_id=current_user.id,
        question_key=question_key,
    ).first()
    if progress is None:
        progress = QuestionProgress(
            user_id=current_user.id,
            question_key=question_key,
            is_marked=True,
        )
        db.session.add(progress)
    else:
        progress.is_marked = not progress.is_marked

    db.session.commit()
    return jsonify({"marked": progress.is_marked})


@app.route("/flashcards/rate", methods=["POST"])
@login_required
def rate_flashcard():
    payload = request.get_json(silent=True) or {}
    qid = (payload.get("qid") or "").strip()
    rating = normalize_flashcard_rating(payload.get("rating"))
    subgroup = normalize_anatomy_subgroup(payload.get("subgroup"))
    questions_found = get_questions_by_ids([qid])
    question = questions_found[0] if questions_found else None
    if not question or not is_anatomy_category_name(question.get("Category")) or not rating:
        return jsonify({"error": "Invalid flashcard rating."}), 400

    progress = record_flashcard_rating(current_user.id, question, rating, subgroup)
    subgroup_questions = get_questions_for_anatomy_subgroup(subgroup)
    return jsonify({
        "ok": True,
        "qid": qid,
        "rating": progress.flashcard_rating,
        "counts": get_flashcard_rating_counts(subgroup_questions, current_user.id),
    })


@app.route("/flashcards/<category>", methods=["GET", "POST"])
@login_required
def flashcards(category):
    if category not in get_categories() or normalize_category(category) != normalize_category(ANATOMY_CATEGORY):
        return redirect(url_for("home"))

    subgroup = normalize_anatomy_subgroup(
        request.args.get("subgroup") or request.form.get("subgroup") or session.get("subgroup")
    )
    if subgroup not in ANATOMY_SUBGROUPS:
        return redirect(url_for("anatomy_sections"))

    all_selected = get_questions_for_category(category, subgroup)
    display_title = get_quiz_display_title(category, subgroup)
    back_url = url_for("anatomy_sections")

    if request.method == "POST":
        order = [qid for qid in session.get("order", []) if qid]
        selected_by_id = {question["ID"]: question for question in all_selected}
        try:
            submitted_ratings = json.loads(request.form.get("ratings_json") or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            submitted_ratings = {}
        if not isinstance(submitted_ratings, dict):
            submitted_ratings = {}

        results, score, rating_counts = build_flashcard_results(
            order,
            selected_by_id,
            submitted_ratings,
        )
        if not order or len(results) != len(order):
            return redirect(url_for(
                "flashcards",
                category=category,
                subgroup=subgroup,
                resume="1",
            ))

        attempt = save_quiz_attempt(
            user_id=current_user.id,
            category=category,
            subgroup=subgroup,
            quiz_mode="test",
            study_format="flashcard",
            title=display_title,
            score=score,
            total_questions=len(order),
            question_ids=order,
            results=results,
            duration_seconds=get_submission_duration(request.form),
        )
        bucket_counts = get_flashcard_rating_counts(all_selected, current_user.id)
        clear_active_quiz_session()
        return render_template(
            "flashcard_result.html",
            category=localize_quiz_title(display_title),
            total=len(order),
            rating_counts=bucket_counts,
            session_rating_counts=rating_counts,
            ratings=FLASHCARD_RATINGS,
            attempt_id=attempt.id,
            subgroup=subgroup,
            product="anatomy",
            home_url=url_for("home"),
            new_session_url=url_for(
                "anatomy_subgroup_setup",
                subgroup=subgroup,
                format="flashcard",
            ),
            history_url=url_for("previous_tests"),
            retest_urls={
                rating: url_for(
                    "flashcards",
                    category="Anatomy",
                    subgroup=subgroup,
                    rating=rating,
                    count=min(count, MAX_QUIZ_QUESTIONS),
                )
                for rating, count in bucket_counts.items()
                if count
            },
        )

    rating_filter = normalize_flashcard_rating(request.args.get("rating"))
    quiz_pool = normalize_quiz_pool(request.args.get("pool"))
    progress_by_key = get_user_progress_by_key(current_user.id)
    selected = (
        filter_questions_for_flashcard_rating(
            all_selected,
            current_user.id,
            rating_filter,
            progress_by_key,
        )
        if rating_filter
        else filter_questions_for_pool(
            all_selected,
            current_user.id,
            quiz_pool,
            progress_by_key,
        )
    )
    if not selected:
        return redirect(url_for(
            "anatomy_subgroup_setup",
            subgroup=subgroup,
            format="flashcard",
        ))

    preserve_current = (
        request.args.get("resume") == "1" or request.args.get("_lang") == "1"
    ) and (
        session.get("category") == category
        and session.get("subgroup") == subgroup
        and bool(session.get("order"))
    )
    if preserve_current:
        available_ids = {question["ID"] for question in all_selected}
        order = [qid for qid in session["order"] if qid in available_ids]
    else:
        question_limit = get_question_limit(request.args.get("count"), len(selected))
        if not question_limit:
            return redirect(url_for(
                "anatomy_subgroup_setup",
                subgroup=subgroup,
                format="flashcard",
            ))
        order = [question["ID"] for question in selected]
        random.shuffle(order)
        order = order[:question_limit]
        session["order"] = order
        session["category"] = category
        session["subgroup"] = subgroup
        session["question_limit"] = question_limit
        session["quiz_pool"] = quiz_pool
        session["quiz_run_id"] = os.urandom(8).hex()

    session["study_format"] = "flashcard"
    session["flashcard_rating_filter"] = rating_filter
    display_questions = [localize_question_for_display(question) for question in all_selected]
    questions_by_id = {question["ID"]: question for question in display_questions}
    current_ratings = {
        qid: (
            progress_by_key.get(get_question_key(questions_by_id[qid])).flashcard_rating
            if progress_by_key.get(get_question_key(questions_by_id[qid]))
            else None
        )
        for qid in order
        if qid in questions_by_id
    }
    return render_template(
        "flashcards.html",
        category=localize_quiz_title(display_title),
        raw_category=category,
        subgroup=subgroup,
        questions_by_id=questions_by_id,
        correct_answers_by_id={
            qid: get_correct_answer_texts(questions_by_id[qid])
            for qid in order
            if qid in questions_by_id
        },
        order=order,
        current_ratings=current_ratings,
        ratings=FLASHCARD_RATINGS,
        rating_counts=get_flashcard_rating_counts(
            all_selected,
            current_user.id,
            progress_by_key,
        ),
        back_url=back_url,
        quiz_run_id=session.get("quiz_run_id") or "flashcards",
        initial_qid=request.args.get("current_qid"),
        switch_to_mcq_url=url_for(
            "quiz",
            category=category,
            subgroup=subgroup,
            resume="1",
        ),
        rate_url=url_for("rate_flashcard"),
        home_url=url_for("home"),
        product="anatomy",
        product_name="Radius",
        product_label="Flashcards",
    )


@app.route("/previous-tests/<int:attempt_id>/retake", methods=["GET", "POST"])
@login_required
def retake_previous_test(attempt_id):
    attempt = QuizAttempt.query.filter_by(id=attempt_id, user_id=current_user.id).first()
    if not attempt:
        abort(404)
    if (
        normalize_category(attempt.category) == "core radiology"
        and not user_has_core_access(current_user)
    ):
        abort(403)

    order = parse_question_ids(attempt.question_ids_json)
    if not order:
        return redirect(url_for("previous_tests"))

    if normalize_study_format(getattr(attempt, "study_format", "mcq")) == "flashcard":
        session["order"] = order
        session["category"] = attempt.category
        session["subgroup"] = attempt.subgroup
        session["question_limit"] = len(order)
        session["quiz_pool"] = "all"
        session["study_format"] = "flashcard"
        session["quiz_run_id"] = os.urandom(8).hex()
        if normalize_category(attempt.category) == "core radiology":
            return redirect(url_for(
                "core_study",
                section_key=attempt.subgroup,
                resume="1",
            ))
        return redirect(url_for(
            "flashcards",
            category=attempt.category,
            subgroup=attempt.subgroup,
            resume="1",
        ))

    selected = get_questions_by_ids(order)
    selected_by_id = {q["ID"]: q for q in selected}
    available_ids = set(selected_by_id)
    order = [qid for qid in order if qid in available_ids]

    if not order:
        return redirect(url_for("previous_tests"))

    if request.method == "POST":
        results, score = grade_quiz_submission(order, selected_by_id, request.form)
        quiz_mode = normalize_quiz_mode(getattr(attempt, "quiz_mode", "test"))
        new_attempt = save_quiz_attempt(
            user_id=current_user.id,
            category=attempt.category,
            subgroup=attempt.subgroup,
            quiz_mode=quiz_mode,
            title=attempt.title,
            score=score,
            total_questions=len(order),
            question_ids=order,
            results=results,
            duration_seconds=get_submission_duration(request.form),
        )
        record_question_results(current_user.id, results, attempt.subgroup)
        clear_active_quiz_session()
        return render_template(
            "result.html",
            category=localize_quiz_title(attempt.title),
            score=score,
            total=len(order),
            results=localize_quiz_results(results),
            back_url=url_for("previous_tests"),
            attempt_id=new_attempt.id,
        )

    session["order"] = order
    session["category"] = attempt.category
    session["subgroup"] = attempt.subgroup
    session["question_limit"] = len(order)
    session["quiz_mode"] = normalize_quiz_mode(getattr(attempt, "quiz_mode", "test"))
    session["quiz_pool"] = "all"
    session["study_format"] = "mcq"
    session["quiz_run_id"] = os.urandom(8).hex()

    return render_quiz_page(
        display_title=attempt.title,
        selected=selected,
        order=order,
        back_url=url_for("previous_tests"),
        quiz_mode=normalize_quiz_mode(getattr(attempt, "quiz_mode", "test")),
        form_action=url_for("retake_previous_test", attempt_id=attempt.id),
    )


@app.route("/quiz/<category>", methods=["GET", "POST"])
@login_required
def quiz(category):
    categories = get_categories()

    if category not in categories:
        return redirect(url_for("home"))
    if request.method == "GET" and normalize_study_format(request.args.get("format")) == "flashcard":
        flashcard_args = request.args.to_dict(flat=True)
        flashcard_args.pop("format", None)
        return redirect(url_for("flashcards", category=category, **flashcard_args))

    subgroup = None
    question_limit = None
    quiz_mode = normalize_quiz_mode(request.args.get("mode"))
    quiz_pool = normalize_quiz_pool(request.args.get("pool"))
    if normalize_category(category) == normalize_category(ANATOMY_CATEGORY):
        subgroup = normalize_anatomy_subgroup(request.args.get("subgroup"))
        if subgroup not in ANATOMY_SUBGROUPS:
            return redirect(url_for("anatomy_sections"))

    all_selected = get_questions_for_category(category, subgroup)
    selected = (
        filter_questions_for_pool(all_selected, current_user.id, quiz_pool)
        if request.method == "GET" and subgroup
        else all_selected
    )
    display_title = get_quiz_display_title(category, subgroup)
    back_url = url_for("anatomy_sections") if subgroup else url_for("home")

    if not selected:
        total_quizzes, accuracy, streak_days = get_user_quiz_stats(current_user.id)
        template_name = "anatomy_sections.html" if subgroup else "home.html"
        template_kwargs = {
            "error": "No questions found.",
        }
        if subgroup:
            template_kwargs["subgroup_cards"] = get_anatomy_subgroup_cards()
        else:
            template_kwargs.update({
                "categories": categories,
                "total_quizzes": total_quizzes,
                "accuracy": accuracy,
                "streak_days": streak_days,
            })
        return render_template(template_name, **template_kwargs)

    if request.method == "GET":
        preserve_current_quiz = (
            request.args.get("_lang") == "1" or request.args.get("resume") == "1"
        ) and (
            session.get("category") == category
            and session.get("subgroup") == subgroup
            and bool(session.get("order"))
        )
        if preserve_current_quiz:
            available_ids = {question["ID"] for question in selected}
            order = [qid for qid in session["order"] if qid in available_ids]
            if order:
                session["study_format"] = "mcq"
                return render_quiz_page(
                    display_title=display_title,
                    selected=selected,
                    order=order,
                    back_url=back_url,
                    quiz_mode=normalize_quiz_mode(session.get("quiz_mode")),
                    initial_qid=request.args.get("current_qid"),
                )

        if subgroup:
            question_limit = get_question_limit(request.args.get("count"), len(selected))
            if not question_limit:
                return redirect(url_for("anatomy_subgroup_setup", subgroup=subgroup))
        else:
            question_limit = len(selected)

        order = [q["ID"] for q in selected]
        random.shuffle(order)
        order = order[:question_limit]

        session["order"] = order
        session["category"] = category
        session["subgroup"] = subgroup
        session["question_limit"] = question_limit
        session["quiz_mode"] = quiz_mode
        session["quiz_pool"] = quiz_pool
        session["study_format"] = "mcq"
        session["quiz_run_id"] = os.urandom(8).hex()

        return render_quiz_page(
            display_title=display_title,
            selected=selected,
            order=order,
            back_url=back_url,
            quiz_mode=quiz_mode,
        )

    order = session.get("order", [])
    quiz_mode = normalize_quiz_mode(session.get("quiz_mode"))
    selected_by_id = {q["ID"]: q for q in selected}
    results, score = grade_quiz_submission(order, selected_by_id, request.form)

    attempt = save_quiz_attempt(
        user_id=current_user.id,
        category=category,
        subgroup=subgroup,
        quiz_mode=quiz_mode,
        title=display_title,
        score=score,
        total_questions=len(order),
        question_ids=order,
        results=results,
        duration_seconds=get_submission_duration(request.form),
    )
    record_question_results(current_user.id, results, subgroup)
    clear_active_quiz_session()

    return render_template(
        "result.html",
        category=localize_quiz_title(display_title),
        score=score,
        total=len(order),
        results=localize_quiz_results(results),
        back_url=back_url,
        attempt_id=attempt.id,
    )


@app.route("/admin")
def admin_home():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect

    question_count = db.session.query(func.count(Question.id)).scalar() or 0
    return render_template(
        "admin_home.html",
        question_count=question_count,
        user_count=db.session.query(func.count(User.id)).scalar() or 0,
    )


@app.route("/admin/payments")
def admin_payments():
    """Show the private payment launch page for the sole administrator."""
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect

    return render_template(
        "admin_payments.html",
        plans=PAYMENT_PLANS,
        payments_enabled=STRIPE_PAYMENTS_ENABLED,
        stripe_configured=bool(stripe and STRIPE_SECRET_KEY),
        payment_status=request.args.get("payment"),
    )


@app.post("/admin/payments/checkout/<plan_key>")
def admin_create_payment_checkout(plan_key: str):
    """Create an admin-only Stripe Checkout session once payments are launched."""
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect

    plan = PAYMENT_PLANS.get(plan_key)
    if not plan:
        abort(404)
    if not STRIPE_PAYMENTS_ENABLED or not stripe or not STRIPE_SECRET_KEY:
        abort(404)

    stripe.api_key = STRIPE_SECRET_KEY
    checkout_session = stripe.checkout.Session.create(
        mode="payment",
        customer_email=current_user.email,
        line_items=[{
            "price_data": {
                "currency": "chf",
                "product_data": {
                    "name": plan["name"],
                    "description": plan["description"],
                },
                "unit_amount": plan["amount"],
            },
            "quantity": 1,
        }],
        metadata={
            "product": "radius",
            "plan_key": plan_key,
            "duration": plan["duration"],
            "admin_user_id": str(current_user.id),
        },
        success_url=(
            url_for("admin_payments", _external=True)
            + "?payment=success&session_id={CHECKOUT_SESSION_ID}"
        ),
        cancel_url=url_for("admin_payments", payment="cancelled", _external=True),
    )
    return redirect(checkout_session.url, code=303)


def get_appointment_week_start(raw_date: str | None = None) -> date:
    """Return the Monday for a date selected in the appointment calendar."""
    try:
        selected_date = datetime.strptime(raw_date or "", "%Y-%m-%d").date()
    except ValueError:
        selected_date = agenda_now().date()
    return selected_date - timedelta(days=selected_date.weekday())


# Patient-facing wording only; the existing code and tariff snapshots stay internal.
PUBLIC_APPOINTMENT_GROUPS = (
    ("Échographie", (
        ("459712", "Échographie abdominale"),
        ("459734", "Échographie des reins et de la vessie"),
        ("460095", "Échographie du cou"),
        ("460294", "Échographie des articulations, muscles ou tendons"),
        ("460250", "Échographie du bassin féminin"),
        ("460235", "Échographie du bassin masculin"),
        ("460272", "Échographie des testicules"),
        ("460110", "Échographie du thorax"),
    )),
    ("Doppler", (
        ("460316", "Doppler des carotides (cou)"),
        ("461156", "Doppler des bras ou des jambes"),
        ("460633", "Doppler des vaisseaux de l’abdomen"),
    )),
)
PUBLIC_APPOINTMENT_LABELS = {
    code: label for _, entries in PUBLIC_APPOINTMENT_GROUPS for code, label in entries
}
APPOINTMENT_PRACTICE_ADDRESS = practice_address()
if AGENDA_ONLY:
    register_wirc_search(app, PUBLIC_APPOINTMENT_GROUPS)


def get_localized_inami_appointment_groups(language: str) -> tuple:
    """Return internal exam codes with readable labels, without showing code numbers."""
    groups = []
    for group_fr, group_nl, entries in INAMI_ULTRASOUND_GROUPS:
        if group_fr == "Élastographies":
            continue
        group_label = group_fr if language == "fr" else group_nl
        localized_entries = []
        for entry in entries:
            label = entry["label_fr"] if language == "fr" else entry["label_nl"]
            localized_entries.append((entry["code"], label))
        groups.append((group_label, tuple(localized_entries)))
    return tuple(groups)


def get_appointment_display_labels(language: str) -> dict[str, str]:
    """Build visible labels for new INAMI and legacy appointment records."""
    labels = {
        code: entry["label_fr"] if language == "fr" else entry["label_nl"]
        for code, entry in INAMI_ULTRASOUND_BY_CODE.items()
        if entry["label_fr"]
    }
    labels.update({
        appointment_type: (
            ULTRASOUND_APPOINTMENT_LABELS_FR.get(appointment_type, appointment_type)
            if language == "fr"
            else appointment_type
        )
        for appointment_type in ULTRASOUND_APPOINTMENT_TYPES
    })
    return labels


def is_valid_patient_name(value: str) -> bool:
    """Require a plausible first and last name, not a short placeholder."""
    parts = (value or "").split()
    letters = [character for character in (value or "")
               if character.isalpha()]
    return len(parts) >= 2 and len(letters) >= 5


def calculate_daily_appointment_finances(
    appointments: list[Appointment],
) -> dict[str, dict[str, int]]:
    """Calculate private daily totals without exposing them to the planner UI."""
    daily_totals = {}
    for appointment in appointments:
        day_key = appointment.starts_at.date().isoformat()
        totals = daily_totals.setdefault(day_key, {
            "appointment_count": 0,
            "reimbursement_cents": 0,
            "patient_share_cents": 0,
            "revenue_cents": 0,
        })
        totals["appointment_count"] += 1
        totals["reimbursement_cents"] += (
            (appointment.inami_exam_reimbursement_cents or 0)
            + (appointment.inami_consult_reimbursement_cents or 0)
        )
        totals["patient_share_cents"] += (
            (appointment.inami_exam_patient_share_cents or 0)
            + (appointment.inami_consult_patient_share_cents or 0)
        )
        totals["revenue_cents"] += appointment.inami_invoice_total_cents or 0
    return daily_totals


def build_appointment_slot_grid(
    week_start: date,
    appointments: list[Appointment],
    language: str = "nl",
    availability_overrides: dict | None = None,
    internal: bool = False,
    reserved_starts=(),
) -> tuple[list[dict], list[dict]]:
    """Align each day's actual appointment slots by position in the weekly view."""
    appointments_by_start = {appointment.starts_at: appointment for appointment in appointments}
    if language == "fr":
        day_labels = ("Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim")
        day_names = (
            "lundi", "mardi", "mercredi", "jeudi",
            "vendredi", "samedi", "dimanche",
        )
    else:
        day_labels = ("Ma", "Di", "Wo", "Do", "Vr", "Za", "Zo")
        day_names = (
            "maandag", "dinsdag", "woensdag", "donderdag",
            "vrijdag", "zaterdag", "zondag",
        )
    days = []
    for offset, (short_label, day_name) in enumerate(zip(day_labels, day_names)):
        day = week_start + timedelta(days=offset)
        days.append({
            "date": day,
            "short_label": short_label,
            "day_name": day_name,
        })

    slots_by_day = []
    for day in days:
        window = APPOINTMENT_WEEKLY_WINDOWS.get(day["date"].weekday())
        if BOOKING_START_DATE and day["date"] < BOOKING_START_DATE:
            window = None
        candidates = set(range(window[0], window[1], APPOINTMENT_SLOT_MINUTES)) if window else set()
        for stamp, is_open in (availability_overrides or {}).items():
            if stamp.date() == day["date"] and (is_open or not internal):
                candidates.add(stamp.hour * 60 + stamp.minute)
        for stamp in reserved_starts:
            if stamp.date() == day["date"]:
                candidates.add(stamp.hour * 60 + stamp.minute)
        for appointment in appointments:
            if appointment.starts_at.date() != day["date"]:
                continue
            start_minute = appointment.starts_at.hour * 60 + appointment.starts_at.minute
            duration_slots = max(1, (appointment.duration_minutes + 9) // 10)
            candidates.update(start_minute + 10 * offset for offset in range(duration_slots))
        day_slots = []
        for minutes_from_midnight in sorted(candidates):
            hour, minute = divmod(minutes_from_midnight, 60)
            starts_at = datetime.combine(day["date"], time(hour=hour, minute=minute))
            appointment = appointments_by_start.get(starts_at) or next((a for a in appointments
                if a.starts_at <= starts_at < a.starts_at + timedelta(minutes=a.duration_minutes)), None)
            day_slots.append({"starts_at": starts_at, "appointment": appointment,
                "day_name": day["day_name"],
                "blocked": not appointment_slot_is_open(starts_at, availability_overrides) or any(
                    a.starts_at < starts_at + timedelta(minutes=10)
                    and a.starts_at + timedelta(minutes=a.duration_minutes) > starts_at
                    for a in appointments)})
        slots_by_day.append(day_slots)

    slot_rows = [{"time_label": "", "slots": [items[index] if index < len(items) else None
                                                    for items in slots_by_day]}
                 for index in range(max((len(items) for items in slots_by_day), default=0))]

    return days, slot_rows


def appointment_slot_is_open(starts_at, overrides=None):
    if BOOKING_START_DATE and starts_at.date() < BOOKING_START_DATE:
        return False
    if overrides is None:
        override = db.session.get(AppointmentSlotOverride, starts_at)
        if override is not None:
            return override.is_open
    elif starts_at in overrides:
        return overrides[starts_at]
    if appointment_slot_is_hard_closed(starts_at):
        return False
    window = APPOINTMENT_WEEKLY_WINDOWS.get(starts_at.weekday())
    minute = starts_at.hour * 60 + starts_at.minute
    return bool(window and window[0] <= minute and minute + 10 <= window[1]
                and (minute - window[0]) % 10 == 0)


def default_appointment_date():
    """Land WIRC on its next consultation, including the initial opening date."""
    current = agenda_now()
    first = max(current.date(), BOOKING_START_DATE or current.date())
    for offset in range(8):
        candidate = first + timedelta(days=offset)
        window = APPOINTMENT_WEEKLY_WINDOWS.get(candidate.weekday())
        if window and (candidate > current.date() or current.hour * 60 + current.minute < window[1]):
            return candidate.isoformat()
    return first.isoformat()


def appointment_slot_is_hard_closed(starts_at):
    if AGENDA_ONLY:
        return False
    minute = starts_at.hour * 60 + starts_at.minute
    return (starts_at.weekday() == 5 and minute >= 13 * 60) or (
        starts_at.weekday() in {1, 3} and minute in {18 * 60 + 10, 18 * 60 + 20})


def appointment_availability_overrides(start, end):
    """Date-specific administrative exceptions, shared by both calendars."""
    return {item.starts_at: item.is_open
              for item in AppointmentSlotOverride.query.filter(
                  AppointmentSlotOverride.starts_at >= start, AppointmentSlotOverride.starts_at < end).all()}


def public_booking_releases_in_pairs():
    settings = db.session.get(AppointmentBookingSettings, 1)
    return settings.release_in_pairs if settings is not None else not AGENDA_ONLY


def public_occupancy(start, end):
    appointments = db.session.query(Appointment.starts_at, Appointment.duration_minutes).filter(
        Appointment.starts_at >= start - timedelta(hours=1), Appointment.starts_at < end).all()
    holds = {stamp for stamp, in db.session.query(AppointmentHold.starts_at).filter(
        AppointmentHold.starts_at >= start, AppointmentHold.starts_at < end)}
    return appointments, holds


def bookable_appointment_slots(day, availability_overrides=None, *, release_in_pairs=None, occupancy=None):
    """Return free public slots, optionally limited to the first adjacent pair."""
    if release_in_pairs is None:
        release_in_pairs = public_booking_releases_in_pairs()
    if availability_overrides is None:
        availability_overrides = {item.starts_at: item.is_open for item in AppointmentSlotOverride.query.filter(
            AppointmentSlotOverride.starts_at >= datetime.combine(day, time.min),
            AppointmentSlotOverride.starts_at < datetime.combine(day + timedelta(days=1), time.min)).all()}
    window = APPOINTMENT_WEEKLY_WINDOWS.get(day.weekday())
    candidates = set(range(window[0], window[1], APPOINTMENT_SLOT_MINUTES)) if window else set()
    candidates.update(stamp.hour * 60 + stamp.minute for stamp, is_open in availability_overrides.items()
                      if stamp.date() == day and is_open)
    if occupancy is None:
        start = datetime.combine(day, time.min)
        occupancy = public_occupancy(start, start + timedelta(days=1))
    appointments, holds = occupancy
    visible_slots = []
    now = agenda_now()
    for minute in sorted(candidates):
        hour, minute_value = divmod(minute, 60)
        stamp = datetime.combine(day, time(hour=hour, minute=minute_value))
        unavailable = (stamp <= now or not appointment_slot_is_open(stamp, availability_overrides)
                       or stamp in holds or any(
                           item.starts_at < stamp + timedelta(minutes=APPOINTMENT_SLOT_MINUTES)
                           and item.starts_at + timedelta(minutes=item.duration_minutes) > stamp
                           for item in appointments))
        if unavailable:
            if release_in_pairs and visible_slots:
                break
            continue
        if release_in_pairs and visible_slots and stamp != visible_slots[-1] + timedelta(minutes=APPOINTMENT_SLOT_MINUTES):
            break
        visible_slots.append(stamp)
        if release_in_pairs and len(visible_slots) == 2:
            break
    return tuple(visible_slots)


def next_bookable_appointment_slot(day, availability_overrides=None):
    """Return the earliest public opening for availability feedback."""
    slots = bookable_appointment_slots(day, availability_overrides)
    return slots[0] if slots else None


def first_public_opening(first, until, release_in_pairs, overrides, occupancy):
    """Use the same availability snapshot and release rules as the weekly display."""
    for offset in range((until - first).days):
        slots = bookable_appointment_slots(first + timedelta(days=offset), overrides,
            release_in_pairs=release_in_pairs, occupancy=occupancy)
        if slots:
            return slots[0]
    return None


def parse_appointment_slot(raw_slot: str | None) -> datetime | None:
    try:
        starts_at = datetime.fromisoformat(raw_slot or "")
    except (TypeError, ValueError):
        return None

    if (
        starts_at.tzinfo is not None
        or starts_at.minute not in range(0, 60, APPOINTMENT_SLOT_MINUTES)
        or starts_at.second != 0
        or starts_at.microsecond != 0
        or starts_at.hour not in range(
            APPOINTMENT_OPENING_HOUR,
            APPOINTMENT_CLOSING_HOUR,
        )
    ):
        return None
    return starts_at


def read_prescription_upload() -> tuple[str, str, bytes]:
    """Validate one private prescription upload before storing it in the database."""
    upload_fields = ("prescription_file", "prescription_photo")
    uploads = [
        request.files.get(field)
        for field in upload_fields
        if request.files.get(field) and request.files.get(field).filename
    ]
    if len(uploads) != 1:
        raise ValueError(l10n(
            "Laad precies een voorschrift op: een PDF of een foto.",
            "Upload exactly one prescription: a PDF or a photo.",
            "Téléversez exactement une ordonnance : un PDF ou une photo.",
        ))

    uploaded_file = uploads[0]
    filename = secure_filename(uploaded_file.filename or "")
    extension = os.path.splitext(filename)[1].lower()
    allowed_file_type = PRESCRIPTION_FILE_TYPES.get(extension)
    if not filename or not allowed_file_type:
        raise ValueError(l10n(
            "Gebruik een PDF, JPG, PNG of WEBP voor het voorschrift.",
            "Use a PDF, JPG, PNG or WEBP for the prescription.",
            "Utilisez un fichier PDF, JPG, PNG ou WEBP pour l'ordonnance.",
        ))

    data = uploaded_file.read(MAX_PRESCRIPTION_UPLOAD_BYTES + 1)
    if not data:
        raise ValueError(l10n(
            "Het opgeladen voorschrift is leeg.",
            "The uploaded prescription is empty.",
            "L'ordonnance téléversée est vide.",
        ))
    if len(data) > MAX_PRESCRIPTION_UPLOAD_BYTES:
        raise ValueError(l10n(
            "Het voorschrift mag maximaal 10 MB groot zijn.",
            "The prescription may not exceed 10 MB.",
            "L'ordonnance ne peut pas dépasser 10 Mo.",
        ))

    mimetype, expected_image_format = allowed_file_type
    if extension == ".pdf":
        if not data.startswith(b"%PDF-"):
            raise ValueError(l10n(
                "Het opgeladen bestand is geen geldige PDF.",
                "The uploaded file is not a valid PDF.",
                "Le fichier téléversé n'est pas un PDF valide.",
            ))
    else:
        try:
            with Image.open(BytesIO(data)) as image:
                image_format = image.format
                image.verify()
        except (UnidentifiedImageError, OSError, SyntaxError):
            raise ValueError(l10n(
                "De foto van het voorschrift kon niet worden gelezen.",
                "The prescription photo could not be read.",
                "La photo de l'ordonnance n'a pas pu être lue.",
            )) from None
        if image_format != expected_image_format:
            raise ValueError(l10n(
                "Het bestandstype komt niet overeen met de gekozen foto.",
                "The file type does not match the selected photo.",
                "Le type de fichier ne correspond pas à la photo sélectionnée.",
            ))

    return filename, mimetype, data


def agenda_now():
    return datetime.now(ZoneInfo("Europe/Brussels")).replace(tzinfo=None)


def agenda_token():
    if "agenda_token" not in session:
        session["agenda_token"] = secrets.token_urlsafe(32)
    return session["agenda_token"]


def slot_is_booked(starts_at):
    nearby = db.session.query(Appointment.starts_at, Appointment.duration_minutes).filter(
        Appointment.starts_at < starts_at + timedelta(minutes=10),
        Appointment.starts_at > starts_at - timedelta(minutes=60),
    ).all()
    return any(a.starts_at + timedelta(minutes=a.duration_minutes) > starts_at for a in nearby)


def claim_agenda_slot(starts_at, token):
    # A public reservation is a persistent internal booking until its form is completed.
    result = db.session.execute(text(
        "INSERT INTO appointment_hold (starts_at, token, expires_at) "
        "VALUES (:start, :token, :expiry) ON CONFLICT (starts_at) DO UPDATE "
        "SET token = :token, expires_at = :expiry "
        "WHERE appointment_hold.token = :token "
        "RETURNING token"
    ).bindparams(bindparam("start", type_=DateTime), bindparam("expiry", type_=DateTime)),
        {"start": starts_at, "token": token, "expiry": datetime.utcnow() + timedelta(days=36500)}).first()
    return result is not None


@app.after_request
def private_agenda_cache(response):
    if request.path.startswith(("/agenda", "/admin/appointments")) or (AGENDA_ONLY and not request.path.startswith("/static/")):
        response.headers["Cache-Control"] = "private, no-store"
    if request.path.startswith("/auth/google/") or request.path == "/login":
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.get("/agenda")
def public_agenda():
    ensure_appointment_schema()
    release_in_pairs = public_booking_releases_in_pairs()
    opening = None
    selected_date = request.args.get("date")
    if AGENDA_ONLY:
        today = max(agenda_now().date(), BOOKING_START_DATE or date.min)
        horizon_start = today - timedelta(days=today.weekday())
        horizon_end = horizon_start + timedelta(weeks=13)
        first = datetime.combine(horizon_start, time.min)
        last = datetime.combine(horizon_end, time.min)
        occupancy = public_occupancy(first, last)
        overrides = appointment_availability_overrides(first, last)
        opening = first_public_opening(today, horizon_end, release_in_pairs, overrides, occupancy)
        if not selected_date:
            selected_date = opening.date().isoformat() if opening else default_appointment_date()
    start = get_appointment_week_start(selected_date)
    end = start + timedelta(days=7)
    if not AGENDA_ONLY or start < horizon_start or end > horizon_end:
        first = datetime.combine(start, time.min)
        last = datetime.combine(end, time.min)
        occupancy = public_occupancy(first, last)
        overrides = appointment_availability_overrides(first, last)
    days, rows = build_appointment_slot_grid(start, [], "fr", overrides)
    for index, day in enumerate(days):
        free = set(bookable_appointment_slots(day["date"], overrides,
            release_in_pairs=release_in_pairs, occupancy=occupancy))
        day["free_count"] = len(free)
        day["slots"] = []
        for row in rows:
            slot = row["slots"][index]
            if slot and not slot["blocked"]:
                slot["unavailable"] = slot["starts_at"] not in free
                day["slots"].append(slot)

    open_days = [day for day in days if day["slots"]]
    preferred = selected_date
    active = next((day for day in open_days if day["date"].isoformat() == preferred), None)
    if not active:
        active = next((day for day in open_days if day["free_count"]), next(iter(open_days), None))
    months = ("janvier", "février", "mars", "avril", "mai", "juin",
              "juillet", "août", "septembre", "octobre", "novembre", "décembre")
    weekdays = ("Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche")
    calendar = dict(consultation_days=days, active=active, months=months, opening=opening, weekdays=weekdays,
                    week_start=start, week_end=end, timedelta=timedelta)
    if request.args.get("fragment") == "1":
        return render_template("_public_week.html", **calendar)
    return render_template("public_agenda.html", **calendar,
        seo=search_metadata("public_agenda", PUBLIC_APPOINTMENT_GROUPS) if AGENDA_ONLY else None,
        agenda_asset_version=max(os.stat(os.path.join(app.static_folder, name)).st_mtime_ns
                                 for name in ("public_agenda.css", "public_booking.js")),
        appointment_groups=PUBLIC_APPOINTMENT_GROUPS,
        csrf_token=agenda_token(), success=request.args.get("success") == "1")


@app.post("/agenda/hold")
def public_agenda_hold():
    ensure_appointment_schema()
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    stamp = parse_appointment_slot(request.form.get("slot_start"))
    exam_code = (request.form.get("inami_code") or "").strip()
    patient_name = (request.form.get("patient_name") or "").strip()
    if (not stamp or stamp <= agenda_now() or not appointment_slot_is_open(stamp)
            or exam_code not in PUBLIC_APPOINTMENT_LABELS or not is_valid_patient_name(patient_name)):
        return jsonify(error="Indiquez le prénom et le nom complets (au moins 5 lettres) et choisissez un examen. Le créneau ne peut pas être réservé sans ces informations."), 400
    if stamp not in bookable_appointment_slots(stamp.date()):
        return jsonify(error="Ce créneau n’est plus disponible. Actualisez l’agenda et choisissez un créneau proposé."), 409
    if not claim_agenda_slot(stamp, agenda_token()) or slot_is_booked(stamp):
        db.session.rollback()
        return jsonify(error="Ce créneau n’est plus disponible."), 409
    db.session.execute(text(
        "DELETE FROM appointment_hold WHERE token = :token AND starts_at != :start"
    ).bindparams(bindparam("start", type_=DateTime)), {"token": agenda_token(), "start": stamp})
    reservation = db.session.get(AppointmentHold, stamp)
    reservation.draft_data = json.dumps({"inami_code": exam_code, "patient_name": patient_name[:255]}, ensure_ascii=False)
    db.session.commit()
    return jsonify(ok=True)


@app.post("/agenda/draft")
def public_agenda_draft():
    ensure_appointment_schema()
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    stamp = parse_appointment_slot(request.form.get("slot_start"))
    hold = db.session.get(AppointmentHold, stamp) if stamp else None
    if not hold or hold.token != agenda_token():
        return jsonify(error="Votre réservation n’est plus disponible."), 409
    code = (request.form.get("inami_code") or "").strip()
    insurance = request.form.get("insurance_status")
    email = (request.form.get("patient_email") or "").strip().lower()
    data = {"patient_name": (request.form.get("patient_name") or "").strip()[:255],
            "patient_email": email[:255], "patient_phone": (request.form.get("patient_phone") or "").strip()[:80],
            "insurance_status": insurance if insurance in {"bim", "normal"} else "",
            "inami_code": code if code in INAMI_ULTRASOUND_BY_CODE else ""}
    try:
        upload = request.files.get("prescription_file")
        if upload and upload.filename:
            filename, mimetype, payload = read_prescription_upload()
            hold.prescription_filename = filename
            hold.prescription_mimetype = mimetype
            hold.prescription_data = payload
    except ValueError as error:
        return jsonify(error=str(error)), 400
    hold.draft_data = json.dumps(data, ensure_ascii=False)
    db.session.commit()
    return jsonify(ok=True)


@app.post("/admin/appointments/availability/mode")
def admin_set_public_booking_mode():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    mode = request.form.get("release_in_pairs")
    if mode not in {"0", "1"}:
        abort(400)
    ensure_appointment_schema()
    release_in_pairs = mode == "1"
    db.session.execute(text(
        "INSERT INTO appointment_booking_settings (id, release_in_pairs) VALUES (1, :release_in_pairs) "
        "ON CONFLICT (id) DO UPDATE SET release_in_pairs = excluded.release_in_pairs"
    ), {"release_in_pairs": release_in_pairs})
    db.session.commit()
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify(ok=True, release_in_pairs=release_in_pairs)
    return redirect(url_for("admin_appointments", date=request.form.get("week_date")))


@app.post("/admin/appointments/booking-alerts")
def admin_set_booking_alerts():
    denied = admin_required()
    if denied:
        return denied
    if not AGENDA_ONLY:
        abort(404)
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    enabled = request.form.get("enabled")
    if enabled not in {"0", "1"}:
        abort(400)
    ensure_appointment_schema()
    connection = active_gmail_connection() if enabled == "1" else None
    if enabled == "1" and connection is None:
        return jsonify(error="Connectez votre compte Gmail pour activer les notifications."), 409
    set_alert_mailbox(connection)
    db.session.commit()
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        settings = alert_settings()
        return jsonify(ok=True, email=settings.email if settings else None)
    return redirect(url_for("admin_appointments", date=request.form.get("week_date"), _anchor="booking-alerts"))


@app.post("/admin/appointments/availability")
def admin_set_appointment_availability():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect
    ensure_appointment_schema()
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    stamp = parse_appointment_slot(request.form.get("slot_start"))
    target_open = request.form.get("is_open") == "1"
    week_date = request.form.get("week_date") or (stamp.date().isoformat() if stamp else "")
    if not stamp or stamp <= agenda_now() or stamp.hour >= APPOINTMENT_CLOSING_HOUR or (target_open and appointment_slot_is_hard_closed(stamp)):
        abort(400)
    nearby = Appointment.query.filter(Appointment.starts_at < stamp + timedelta(minutes=10),
        Appointment.starts_at > stamp - timedelta(minutes=60)).all()
    if any(a.starts_at + timedelta(minutes=a.duration_minutes) > stamp for a in nearby):
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify(error="Un rendez-vous occupe déjà ce créneau."), 409
        return redirect(url_for("admin_appointments", date=week_date, error="Un rendez-vous occupe déjà ce créneau."))
    if AppointmentHold.query.filter_by(starts_at=stamp).first():
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify(error="Une réservation occupe déjà ce créneau."), 409
        return redirect(url_for("admin_appointments", date=week_date, error="Une réservation occupe déjà ce créneau."))
    override = db.session.get(AppointmentSlotOverride, stamp)
    default_open = appointment_slot_is_open(stamp, {})
    if target_open == default_open:
        if override:
            db.session.delete(override)
    elif override:
        override.is_open = target_open
        override.updated_at = datetime.utcnow()
    else:
        db.session.add(AppointmentSlotOverride(starts_at=stamp, is_open=target_open))
    db.session.commit()
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        day_name = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")[stamp.weekday()]
        return jsonify(ok=True, is_open=target_open, starts_at=stamp.isoformat(timespec="minutes"),
                       next_slot=(next_bookable_appointment_slot(stamp.date()).isoformat(timespec="minutes")
                                  if next_bookable_appointment_slot(stamp.date()) else None),
                       label=f"{day_name.capitalize()} {stamp.strftime('%d/%m')}, {stamp.strftime('%H:%M')} - {(stamp + timedelta(minutes=10)).strftime('%H:%M')}")
    return redirect(url_for("admin_appointments", date=week_date))


@app.post("/admin/appointments/availability/day")
def admin_close_appointment_day():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect
    ensure_appointment_schema()
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    try:
        target_day = date.fromisoformat(request.form.get("day", ""))
    except ValueError:
        abort(400)
    if target_day < agenda_now().date():
        abort(400)
    # Reopening restores the usual hours and previously configured custom slots,
    # never the whole 24-hour day. Existing bookings are not changed.
    target_open = request.form.get("is_open", "0") == "1"

    overrides = {item.starts_at: item for item in AppointmentSlotOverride.query.filter(
        AppointmentSlotOverride.starts_at >= datetime.combine(target_day, time.min),
        AppointmentSlotOverride.starts_at < datetime.combine(target_day + timedelta(days=1), time.min),
    ).all()}
    window = APPOINTMENT_WEEKLY_WINDOWS.get(target_day.weekday())
    minutes = set(range(window[0], window[1], APPOINTMENT_SLOT_MINUTES)) if window else set()
    minutes.update(stamp.hour * 60 + stamp.minute for stamp in overrides
                   if not appointment_slot_is_hard_closed(stamp))
    day_start = datetime.combine(target_day, time.min)
    day_end = day_start + timedelta(days=1)
    appointments = Appointment.query.filter(
        Appointment.starts_at >= day_start - timedelta(days=1),
        Appointment.starts_at < day_end,
    ).all()
    holds = {hold.starts_at for hold in AppointmentHold.query.filter(
        AppointmentHold.starts_at >= datetime.combine(target_day, time.min),
        AppointmentHold.starts_at < datetime.combine(target_day + timedelta(days=1), time.min),
    ).all()}
    now = agenda_now()
    changed_slots = []
    protected_count = 0
    for minute in sorted(minutes):
        stamp = datetime.combine(target_day, time(hour=minute // 60, minute=minute % 60))
        if stamp <= now or appointment_slot_is_hard_closed(stamp):
            continue
        if stamp in holds or any(a.starts_at < stamp + timedelta(minutes=APPOINTMENT_SLOT_MINUTES)
                                 and a.starts_at + timedelta(minutes=a.duration_minutes) > stamp
                                 for a in appointments):
            protected_count += 1
            continue
        if appointment_slot_is_open(stamp, {key: item.is_open for key, item in overrides.items()}) == target_open:
            continue
        override = overrides.get(stamp)
        if override:
            override.is_open = target_open
            override.updated_at = datetime.utcnow()
        else:
            db.session.add(AppointmentSlotOverride(starts_at=stamp, is_open=target_open))
        changed_slots.append(stamp.isoformat(timespec="minutes"))
    db.session.commit()
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify(ok=True, day=target_day.isoformat(), is_open=target_open,
                       changed_slots=changed_slots, protected_count=protected_count,
                       closed_slots=[] if target_open else changed_slots,
                       opened_slots=changed_slots if target_open else [])
    return redirect(url_for("admin_appointments", date=target_day.isoformat()))


@app.post("/admin/appointments/internal/availability/day")
def admin_internal_day_availability():
    denied = admin_required()
    if denied:
        return denied
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    ensure_appointment_schema()
    try:
        target_day = date.fromisoformat(request.form.get("day", ""))
    except ValueError:
        return jsonify(error="Choisissez une date valide."), 400
    action = request.form.get("action", "")
    if target_day < agenda_now().date() or action not in {"open", "close", "replace", "reset"}:
        return jsonify(error="Choisissez une journée actuelle ou future et une action valide."), 400
    start = datetime.combine(target_day, time.min)
    end = start + timedelta(days=1)
    stored = {item.starts_at: item for item in AppointmentSlotOverride.query.filter(
        AppointmentSlotOverride.starts_at >= start, AppointmentSlotOverride.starts_at < end).all()}
    effective = {stamp: item.is_open for stamp, item in stored.items()}
    window = APPOINTMENT_WEEKLY_WINDOWS.get(target_day.weekday())
    candidates = set(range(window[0], window[1], 10)) if window else set()
    candidates.update(stamp.hour * 60 + stamp.minute for stamp in effective)
    first, last = request.form.get("start_time", ""), request.form.get("end_time", "")
    custom = bool(first or last)
    if custom:
        try:
            def minute_value(value):
                if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
                    raise ValueError()
                hours, minutes = map(int, value.split(":"))
                if minutes not in range(0, 60, 10):
                    raise ValueError()
                return hours * 60 + minutes
            first_minute, last_minute = minute_value(first), minute_value(last)
            if not 8 * 60 <= first_minute < last_minute <= 21 * 60:
                raise ValueError()
        except ValueError:
            return jsonify(error="Indiquez une plage entre 08:00 et 21:00, par pas de 10 minutes, avec une fin après le début."), 400
        selected = set(range(first_minute, last_minute, 10))
    else:
        usual = window or (18 * 60 + 30, 20 * 60 + 10)
        selected = candidates if action == "close" else set(range(usual[0], usual[1], 10))
    if action == "replace" and not custom:
        return jsonify(error="Indiquez les heures de début et de fin."), 400
    affected = candidates | selected if action == "replace" else selected
    appointments = Appointment.query.filter(Appointment.starts_at < end,
        Appointment.starts_at >= start - timedelta(days=1)).all()
    holds = {item.starts_at for item in AppointmentHold.query.filter(
        AppointmentHold.starts_at >= start, AppointmentHold.starts_at < end).all()}
    protected = 0
    changed = []
    for minute in sorted(affected if action != "reset" else {stamp.hour * 60 + stamp.minute for stamp in stored}):
        stamp = start + timedelta(minutes=minute)
        if stamp <= agenda_now():
            continue
        if stamp in holds or any(item.starts_at < stamp + timedelta(minutes=10)
                and item.starts_at + timedelta(minutes=item.duration_minutes) > stamp for item in appointments):
            protected += 1
            continue
        item = stored.get(stamp)
        if action == "reset":
            if item:
                db.session.delete(item)
                changed.append(stamp.isoformat(timespec="minutes"))
            continue
        target_open = minute in selected if action == "replace" else action == "open"
        if item and item.is_open == target_open:
            continue
        if item is None:
            item = AppointmentSlotOverride(starts_at=stamp)
            db.session.add(item)
        item.is_open = target_open
        item.updated_at = datetime.utcnow()
        changed.append(stamp.isoformat(timespec="minutes"))
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify(error="Les horaires n’ont pas été enregistrés. Réessayez."), 503
    return jsonify(ok=True, day=target_day.isoformat(), changed_slots=changed,
                   protected_count=protected, scope="shared")


@app.post("/admin/appointments/internal/availability")
def admin_internal_slot_availability():
    denied = admin_required()
    if denied:
        return denied
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    ensure_appointment_schema()
    stamp = parse_appointment_slot(request.form.get("slot_start"))
    if stamp is None or stamp <= agenda_now() or request.form.get("is_open") not in {"0", "1"}:
        return jsonify(error="Choisissez un créneau futur valide."), 400
    if slot_is_booked(stamp) or db.session.get(AppointmentHold, stamp):
        return jsonify(error="Ce créneau contient déjà un rendez-vous ou une réservation."), 409
    item = db.session.get(AppointmentSlotOverride, stamp)
    if item is None:
        item = AppointmentSlotOverride(starts_at=stamp)
        db.session.add(item)
    item.is_open = request.form["is_open"] == "1"
    item.updated_at = datetime.utcnow()
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify(error="Créneau non enregistré. Réessayez."), 503
    return jsonify(ok=True, starts_at=stamp.isoformat(timespec="minutes"), is_open=item.is_open, scope="shared")


def build_internal_patient_rows(records):
    """One chronological row per booking; never merge people by their names."""
    records = sorted(records, key=lambda item: item.starts_at)
    keys = [appointment_report_key(item) for item in records]
    reports, details = set(), {}
    # Stay within database parameter limits for a practice's entire history.
    for offset in range(0, len(keys), 500):
        batch = keys[offset:offset + 500]
        reports.update(r.context_key for r in db.session.query(AppointmentReport.context_key).filter(
            AppointmentReport.context_key.in_(batch)).all())
        details.update((d.context_key, d) for d in AppointmentPatientDetails.query.filter(
            AppointmentPatientDetails.context_key.in_(batch)).all())
    labels = {**get_appointment_display_labels("fr"), **PUBLIC_APPOINTMENT_LABELS}
    rows = []
    for record in records:
        key = appointment_report_key(record)
        booked = isinstance(record, Appointment)
        code = (record.inami_code or record.appointment_type) if booked else record.draft.get("inami_code", "")
        rows.append(dict(appointment_id=record.id if booked else "",
            register_key=key,
            reservation_start="" if booked else record.starts_at.isoformat(timespec="minutes"),
            starts_at=record.starts_at,
            name=record.patient_name if booked else record.draft.get("patient_name") or "À compléter",
            examination=labels.get(code, "Examen à compléter"),
            national_number=details[key].national_number if key in details else "",
            billing_code=details[key].billing_code if key in details else "",
            has_prescription=bool(record.prescription_filename), has_report=key in reports,
            registration_label="Rendez-vous enregistré" if booked else "Réservation enregistrée"))
    return rows


def all_internal_patient_rows(include_removed=False):
    appointments = Appointment.query.options(load_only(
        Appointment.id, Appointment.starts_at, Appointment.patient_name, Appointment.created_at,
        Appointment.inami_code, Appointment.appointment_type, Appointment.prescription_filename)).all()
    booked_starts = {item.starts_at for item in appointments}
    holds = AppointmentHold.query.options(load_only(AppointmentHold.starts_at, AppointmentHold.token,
        AppointmentHold.draft_data, AppointmentHold.prescription_filename)).all()
    rows = build_internal_patient_rows([*appointments, *(h for h in holds if h.starts_at not in booked_starts)])
    rows = sorted([*rows, *historical_riziv_rows()], key=lambda item: item["starts_at"])
    removed = {item.context_key for item in InternalRegisterExclusion.query.filter_by(is_removed=True).all()}
    for row in rows:
        row["is_removed"] = row["register_key"] in removed
    return rows if include_removed else [row for row in rows if not row["is_removed"]]


@app.post("/admin/appointments/register/row")
def admin_set_register_row():
    denied = admin_required()
    if denied:
        return denied
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    ensure_appointment_schema()
    key, action = request.form.get("key", ""), request.form.get("action", "")
    if action not in {"remove", "restore"}:
        abort(400)
    if not any(row["register_key"] == key for row in all_internal_patient_rows(include_removed=True)):
        abort(404)
    marker = db.session.get(InternalRegisterExclusion, key)
    target_removed = action == "remove"
    if marker is None:
        marker = InternalRegisterExclusion(context_key=key, updated_by=current_user.id)
        db.session.add(marker)
    marker.is_removed = target_removed
    marker.updated_at = datetime.utcnow()
    marker.updated_by = current_user.id
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify(error="Modification non enregistrée. Réessayez ; la ligne reste accessible."), 503
    return jsonify(ok=True, key=key, is_removed=target_removed)


@app.get("/admin/appointments/riziv")
def admin_riziv_patient_list():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect
    ensure_appointment_schema()
    rows = all_internal_patient_rows()
    return jsonify(ok=True, total=len(rows),
                   html=render_template("_riziv_patient_table.html", patient_rows=rows))


@app.get("/admin/appointments/riziv.csv")
def admin_riziv_patient_csv():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect
    ensure_appointment_schema()
    output = StringIO(newline="")
    writer = csv.writer(output, delimiter=";", lineterminator="\r\n")
    writer.writerow(["N° ligne", "Date", "Heure", "Patient", "N° dossier (registre national)", "Examen", "Enregistrement", "Code RIZIV"])
    def safe_cell(value):
        value = str(value)
        # Prevent spreadsheet formula execution without changing the DB value.
        return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")) else value
    for index, patient in enumerate(all_internal_patient_rows(), 1):
        writer.writerow([index, patient["starts_at"].strftime("%d/%m/%Y"), "" if patient.get("date_only") else patient["starts_at"].strftime("%H:%M"),
            safe_cell(patient["name"]), patient["national_number"], safe_cell(patient["examination"]), patient["registration_label"], patient.get("billing_code", "")])
    response = app.response_class("\ufeff" + output.getvalue(), mimetype="text/csv")
    response.headers["Content-Disposition"] = f'attachment; filename="liste-riziv-{agenda_now().date().isoformat()}.csv"'
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/admin/appointments")
def admin_appointments():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect

    ensure_appointment_schema()
    requested_date = request.args.get("date")
    if AGENDA_ONLY and not requested_date:
        requested_date = default_appointment_date()
    try:
        shift_date = date.fromisoformat(requested_date or "")
    except ValueError:
        shift_date = agenda_now().date()
    week_start = get_appointment_week_start(requested_date)
    week_end = week_start + timedelta(days=7)
    availability_overrides = appointment_availability_overrides(datetime.combine(week_start, time.min),
                                                          datetime.combine(week_end, time.min))
    appointments = (
        Appointment.query
        .options(defer(Appointment.prescription_data))
        .filter(
            Appointment.starts_at >= datetime.combine(week_start, time.min),
            Appointment.starts_at < datetime.combine(week_end, time.min),
        )
        .order_by(Appointment.starts_at.asc())
        .all()
    )
    holds = AppointmentHold.query.options(defer(AppointmentHold.prescription_data)).filter(
        AppointmentHold.starts_at >= datetime.combine(week_start, time.min),
        AppointmentHold.starts_at < datetime.combine(week_end, time.min)).all()
    language = get_current_language()
    days, slot_rows = build_appointment_slot_grid(
        week_start,
        appointments,
        language=language,
        availability_overrides=availability_overrides,
        internal=True, reserved_starts=[hold.starts_at for hold in holds],
    )
    reserved = {hold.starts_at for hold in holds}
    reservation_by_start = {hold.starts_at: hold for hold in holds}
    for row in slot_rows:
        for slot in row['slots']:
            if slot is None:
                continue
            # Keep the patient identifiable internally throughout a longer visit.
            if not slot['appointment']:
                slot['appointment'] = next((a for a in appointments
                    if a.starts_at <= slot['starts_at'] < a.starts_at + timedelta(minutes=a.duration_minutes)), None)
            slot['reservation'] = reservation_by_start.get(slot['starts_at']) if not slot['appointment'] else None
            slot['is_open'] = appointment_slot_is_open(slot['starts_at'], availability_overrides)
            slot['can_manage'] = not slot['appointment'] and not slot['reservation'] and slot['starts_at'] > agenda_now()
            move_record = slot['appointment'] or slot['reservation']
            slot['move_key'] = appointment_report_key(move_record) if move_record else ''
            slot['block_reason'] = (
                'Réservation en cours' if slot['starts_at'] in reserved
                else 'Fermé par le cabinet' if not slot['is_open']
                else 'Créneau passé'
            )
            occupied = slot['blocked'] or slot['starts_at'] in reserved or slot['starts_at'] <= agenda_now()
            slot['waiting'] = False
            slot['blocked'] = occupied
    appointment_type_labels = {**get_appointment_display_labels(language), **PUBLIC_APPOINTMENT_LABELS}
    appointment_groups = get_localized_inami_appointment_groups(language)
    for index, day in enumerate(days):
        day["has_slots"] = any(row["slots"][index] is not None for row in slot_rows)
        window = APPOINTMENT_WEEKLY_WINDOWS.get(day["date"].weekday(), (18 * 60 + 30, 20 * 60 + 10))
        # Prefill one contiguous opening, never a span across closed gaps or old
        # overrides. An isolated booked slot must not expand the suggested hours.
        openings = sorted(slot["starts_at"].hour * 60 + slot["starts_at"].minute
            for row in slot_rows if (slot := row["slots"][index]) is not None and slot["is_open"])
        groups = []
        for minute in openings:
            if groups and minute == groups[-1][-1] + 10:
                groups[-1].append(minute)
            else:
                groups.append([minute])
        longest = max(groups, key=len) if groups else None
        first, last = (longest[0], longest[-1] + 10) if longest else window
        day["start_time"] = f"{first // 60:02d}:{first % 60:02d}"
        day["end_time"] = f"{last // 60:02d}:{last % 60:02d}"
    week_holds = [h for h in holds if week_start <= h.starts_at.date() < week_end
                  and h.starts_at not in {a.starts_at for a in appointments}]
    patient_rows = build_internal_patient_rows([*appointments, *week_holds])
    # Keep financial aggregates request-private. They are deliberately not
    # passed to the template or rendered anywhere in the planner.
    g.appointment_financial_totals = calculate_daily_appointment_finances(
        appointments
    )
    context = dict(
        patient_rows=patient_rows,
        release_in_pairs=public_booking_releases_in_pairs(),
        agenda_asset_version=os.stat(os.path.join(app.static_folder, 'internal_agenda.js')).st_mtime_ns,
        shift_appointments=[a for a in appointments if a.starts_at.date() == shift_date],
        shift_date=shift_date,
        appointments_asset_version=os.stat(os.path.join(app.static_folder, 'appointments.css')).st_mtime_ns,
        report_asset_version=os.stat(os.path.join(app.static_folder, 'internal_reporting.js')).st_mtime_ns,
        historical_asset_version=os.stat(os.path.join(app.static_folder, 'internal_history.js')).st_mtime_ns,
        historical_examinations=tuple(PUBLIC_APPOINTMENT_LABELS.values()),
        internal_billing_choices=INTERNAL_INAMI_CHOICES,
        billing_asset_version=os.stat(os.path.join(app.static_folder, 'internal_billing.js')).st_mtime_ns,
        move_asset_version=os.stat(os.path.join(app.static_folder, 'internal_moves.js')).st_mtime_ns,
        google_oauth_ready=google_oauth_configured(),
        gmail_sender=(active_gmail_connection().email if active_gmail_connection() else None),
        week_start=week_start,
        week_end=week_end,
        selected_date=(requested_date or week_start.isoformat()),
        today=agenda_now().date(),
        timedelta=timedelta,
        days=days,
        slot_rows=slot_rows,
        booked_count=len(patient_rows),
        available_count=sum(not slot['blocked'] and not slot['appointment']
                            for row in slot_rows for slot in row['slots'] if slot is not None),
        appointment_groups=appointment_groups,
        appointment_type_labels=appointment_type_labels,
        slot_duration_minutes=APPOINTMENT_SLOT_MINUTES,
        csrf_token=agenda_token(),
        error=(request.args.get("error") or "").strip(),
        success=(request.args.get("success") or "").strip(),
    )
    if request.args.get("fragment") == "calendar":
        return jsonify(ok=True, html=render_template("_internal_calendar_grid.html", **context),
                       available_count=context["available_count"], booked_count=context["booked_count"], patient_total=len(patient_rows),
                       patient_list_html=render_template("_internal_patient_list.html", **context),
                       day_summary_html=render_template("_internal_day_summary.html", **context))
    if AGENDA_ONLY:
        settings = alert_settings()
        google_calendar = calendar_connection()
        sender = confirmation_sender(user_has_admin_access)
        context.update(confirmation_sender=sender.email if sender and google_oauth_configured() else None,
                       confirmation_issues=PatientConfirmation.query.filter_by(status='unconfirmed').count(),
                       confirmation_retries=PatientConfirmation.query.filter_by(status='retry').count(),
                       cancellation_issues=BookingAlert.query.filter_by(subscription=CANCELLATIONS, status='unconfirmed').count(),
                       cancellation_retries=BookingAlert.query.filter_by(subscription=CANCELLATIONS, status='retry').count(),
                       booking_alert_email=settings.email if settings else None,
                       booking_alert_status=alert_status(settings),
                       google_calendar=google_calendar,
                       calendar_owner=google_calendar is None or google_calendar.user_id == current_user.id)
    return render_template("admin_appointments.html", **context)


@app.post("/agenda/book", endpoint="public_book_appointment")
@app.post("/admin/appointments/book")
def admin_book_appointment():
    public = request.endpoint == "public_book_appointment"
    if not public:
        admin_redirect = desk_required()
        if admin_redirect:
            return admin_redirect
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)

    ensure_appointment_schema()
    starts_at = parse_appointment_slot(request.form.get("slot_start"))
    return_to = 'reception_day' if reception.secretary() or request.form.get('desk')=='1' else 'admin_appointments'
    if reception.secretary() and (not starts_at or starts_at<=agenda_now()):
        return redirect(url_for(return_to,error="Choisissez un créneau futur."))
    week_date = (request.form.get("week_date") or "").strip()
    patient_name = (request.form.get("patient_name") or "").strip()
    patient_email = (request.form.get("patient_email") or "").strip().lower()
    patient_phone = (request.form.get("patient_phone") or "").strip()
    inami_code = (request.form.get("inami_code") or "").strip()
    notes = (request.form.get("notes") or "").strip()
    doctor = (request.form.get("referring_doctor") or "").strip()
    insurance = request.form.get("insurance_status")
    if public and (not starts_at or starts_at <= agenda_now() or not appointment_slot_is_open(starts_at)):
        return jsonify(error="Choisissez un créneau futur parmi les horaires disponibles.", slot_unavailable=True), 400
    if any(len(value) > limit for value, limit in (
        (patient_name, 255), (patient_email, 255), (patient_phone, 80), (doctor, 255), (notes, 2000)
    )):
        abort(400)
    if public and (not is_valid_patient_name(patient_name) or (patient_email and not valid_email(patient_email))
                   or inami_code not in PUBLIC_APPOINTMENT_LABELS):
        return jsonify(error="Vérifiez le prénom et le nom complets, l’adresse e-mail et l’examen."), 400
    if public:
        existing_hold = db.session.get(AppointmentHold, starts_at)
        own_hold = existing_hold is not None and existing_hold.token == agenda_token()
        if not own_hold and starts_at not in bookable_appointment_slots(starts_at.date()):
            return jsonify(error="Ce créneau n’est plus disponible.", slot_unavailable=True), 409

    if not starts_at or not is_valid_patient_name(patient_name):
        return redirect(url_for(return_to, date=week_date,
            error=l10n("Vul de volledige voor- en achternaam in (minstens 5 letters).",
                       "Enter the full first and last name (at least 5 letters).",
                       "Indiquez le prénom et le nom complets (au moins 5 lettres).")))
    if not appointment_slot_is_open(starts_at):
        if public:
            return jsonify(error="Ce créneau n’est plus disponible.", slot_unavailable=True), 409
        return redirect(url_for(return_to, date=week_date,
                                error='Ce créneau se situe en dehors des horaires de consultation.'))
    if patient_email and not valid_email(patient_email):
        return redirect(url_for(
            return_to,
            date=week_date,
            error=l10n(
                "Vul een geldig e-mailadres in.",
                "Enter a valid email address.",
                "Saisissez une adresse e-mail valide.",
            ),
        ))
    inami_entry = INAMI_ULTRASOUND_BY_CODE.get(inami_code)
    if inami_entry is None:
        return redirect(url_for(
            return_to,
            date=week_date,
            error=l10n(
                "Kies een echografieonderzoek uit de lijst.",
                "Choose an ultrasound examination from the list.",
                "Choisissez un examen échographique dans la liste.",
            ),
        ))
    try:
        if any(f.filename for f in request.files.values()):
            prescription_filename, prescription_mimetype, prescription_data = read_prescription_upload()
        elif public and existing_hold and existing_hold.prescription_data:
            prescription_filename = existing_hold.prescription_filename
            prescription_mimetype = existing_hold.prescription_mimetype
            prescription_data = existing_hold.prescription_data
        else:
            prescription_filename, prescription_mimetype, prescription_data = None, None, None
    except ValueError as error:
        if public:
            return jsonify(error=str(error)), 400
        return redirect(url_for(
            return_to,
            date=week_date,
            error=str(error),
        ))
    if not claim_agenda_slot(starts_at, agenda_token()) or slot_is_booked(starts_at):
        db.session.rollback()
        if public:
            return jsonify(error="Ce créneau n’est plus disponible.", slot_unavailable=True), 409
        return redirect(url_for(
            return_to,
            date=week_date,
            error=l10n(
                "Dit tijdstip is net ingenomen. Kies een ander beschikbaar kwartier.",
                "This time has just been booked. Choose another available slot.",
                "Ce créneau vient d'être réservé. Choisissez un autre créneau disponible.",
            ),
        ))

    appointment = Appointment(
        starts_at=starts_at,
        patient_name=patient_name,
        patient_email=patient_email,
        patient_phone=patient_phone or None,
        referring_doctor=doctor or None,
        insurance_status=insurance if insurance in {"bim", "normal"} else None,
        duration_minutes=10,
        appointment_type=inami_code,
        inami_code=inami_code,
        inami_consult_code=INAMI_CONSULTATION_CODE,
        inami_n_value=inami_entry["n_value"],
        inami_exam_reimbursement_cents=inami_entry["exam_reimbursement_cents"],
        inami_exam_patient_share_cents=inami_entry["exam_patient_share_cents"],
        inami_exam_total_cents=inami_entry["exam_total_cents"],
        inami_consult_reimbursement_cents=inami_entry["consult_reimbursement_cents"],
        inami_consult_patient_share_cents=inami_entry["consult_patient_share_cents"],
        inami_consult_total_cents=inami_entry["consult_total_cents"],
        inami_invoice_total_cents=inami_entry["invoice_total_cents"],
        inami_tariff_effective_date=INAMI_TARIFF_EFFECTIVE_DATE,
        notes=notes or None,
        prescription_filename=prescription_filename,
        prescription_mimetype=prescription_mimetype,
        prescription_data=prescription_data,
    )
    queued_alert = False
    confirm_by_email = AGENDA_ONLY and bool(patient_email)
    try:
        confirmation_pdf = (create_appointment_confirmation_pdf(
            patient_name=patient_name,
            starts_at=starts_at,
            examination=PUBLIC_APPOINTMENT_LABELS[inami_code],
            practice_address=APPOINTMENT_PRACTICE_ADDRESS,
            email=patient_email,
            phone=patient_phone,
            prescription_attached=bool(prescription_filename),
        ) if public else None)
        db.session.add(appointment)
        # The slot claim must also be consumed for a manual admin booking;
        # otherwise it leaves a second, phantom reservation on the same slot.
        hold = db.session.get(AppointmentHold, starts_at)
        if hold:
            saved_report = AppointmentReport.query.filter_by(context_key=appointment_report_key(hold)).first()
            if saved_report:
                saved_report.context_key = appointment_report_key(appointment)
            patient_details = db.session.get(AppointmentPatientDetails, appointment_report_key(hold))
            if patient_details:
                patient_details.context_key = appointment_report_key(appointment)
            patient_invoice = PatientInvoice.query.filter_by(context_key=appointment_report_key(hold)).first()
            if patient_invoice:
                patient_invoice.context_key = appointment_report_key(appointment)
            db.session.delete(hold)
        if not public and AGENDA_ONLY:
            reception.event(None, f"Rendez-vous créé · {appointment_report_key(appointment)} · {starts_at}")
        if confirm_by_email:
            queue_patient_confirmation(appointment)
        if public and AGENDA_ONLY:
            queued_alert = queue_booking_alert(starts_at)
        db.session.commit()
    except Exception:
        db.session.rollback()
        if public:
            return jsonify(error="Réservation impossible. Veuillez réessayer."), 409
        return redirect(url_for(
            return_to,
            date=week_date,
            error=l10n(
                "Dit tijdstip kon niet worden vastgelegd. Probeer opnieuw.",
                "This time could not be booked. Please try again.",
                "Ce créneau n'a pas pu être réservé. Veuillez réessayer.",
            ),
        ))

    if AGENDA_ONLY:
        wake_calendar_worker()
    if queued_alert or confirm_by_email:
        wake_booking_alert_worker()
    if public:
        response = make_response(confirmation_pdf)
        response.headers["Content-Type"] = "application/pdf"
        response.headers["Content-Disposition"] = 'inline; filename="confirmation-rendez-vous.pdf"'
        if confirm_by_email:
            response.headers["X-WIRC-Confirmation"] = "queued"
        return response
    return redirect(url_for(
        return_to,
        date=week_date,
        success=l10n(
            "De echografieafspraak is ingepland.",
            "The ultrasound appointment has been scheduled.",
            "Le rendez-vous d'échographie a été planifié.",
        ),
    ))


def appointment_report_key(record):
    """Distinguish rebookings even when SQLite reuses an appointment id."""
    if isinstance(record, Appointment):
        identity = f"appointment:{record.id}:{record.created_at}:{record.starts_at}:{record.patient_name}"
    else:
        identity = f"reservation:{record.starts_at}:{record.token}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def active_gmail_connection():
    if not google_oauth_configured() or not current_user.is_authenticated:
        return None
    connection = db.session.get(GmailConnection, current_user.id)
    return connection if connection and connection.email.lower() == current_user.email.lower() else None


def appointment_patient_record(values):
    appointment_id = values.get("appointment_id", type=int)
    record = db.session.get(Appointment, appointment_id) if appointment_id else None
    if appointment_id and record is None:
        abort(404)
    if not record:
        stamp = parse_appointment_slot(values.get("reservation_start"))
        record = db.session.get(AppointmentHold, stamp) if stamp else None
        if not record:
            abort(404)
    return record


def appointment_report_context(values):
    record = appointment_patient_record(values)
    if isinstance(record, Appointment):
        patient_name, starts_at = record.patient_name, record.starts_at
        exam_code = record.inami_code or record.appointment_type
    else:
        patient_name, starts_at = record.draft.get("patient_name", ""), record.starts_at
        exam_code = record.draft.get("inami_code", "")
    examination = PUBLIC_APPOINTMENT_LABELS.get(exam_code) or get_appointment_display_labels("fr").get(exam_code, "Examen échographique")
    return appointment_report_key(record), patient_name, starts_at, examination


def private_prescription_links(record):
    if not record.prescription_data:
        return None
    context = ({"appointment_id": record.id} if isinstance(record, Appointment)
               else {"reservation_start": record.starts_at.isoformat(timespec="minutes")})
    return {"filename": record.prescription_filename, "mimetype": record.prescription_mimetype,
            "view_url": url_for("admin_patient_prescription", **context, inline="1"),
            "download_url": url_for("admin_patient_prescription", **context)}


@app.route("/admin/appointments/patient", methods=["GET", "POST"])
def admin_patient_details():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect
    if request.method == "POST" and not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    ensure_appointment_schema()
    record = appointment_patient_record(request.form if request.method == "POST" else request.args)
    key = appointment_report_key(record)
    details = db.session.get(AppointmentPatientDetails, key)
    if request.method == "POST":
        raw = (request.form.get("national_number") or "").strip()
        number = re.sub(r"[ .-]", "", raw)
        if number and not re.fullmatch(r"[0-9]{11}", number):
            return jsonify(error="Le numéro de registre national doit contenir 11 chiffres, ou rester vide."), 400
        billing_code = request.form.get("billing_code", details.billing_code if details else "").strip()
        if billing_code and billing_code not in INTERNAL_INAMI_CODES:
            return jsonify(error="Choisissez une prestation dans la liste des codes RIZIV / INAMI."), 400
        if details is None:
            details = AppointmentPatientDetails(context_key=key)
            db.session.add(details)
        details.national_number = number
        details.billing_code = billing_code
        details.updated_at = datetime.utcnow()
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return jsonify(error="Identifiant non enregistré. Réessayez sans fermer le dossier."), 503
    return jsonify(ok=True, national_number=details.national_number if details else "",
                   billing=report_billing(key) if AGENDA_ONLY and request.method == 'GET' else None,
                   billing_code=details.billing_code if details else "",
                   prescription=private_prescription_links(record))


@app.route("/admin/appointments/patient/prescription", methods=["GET", "POST"])
def admin_patient_prescription():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect
    if request.method == "POST" and not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    ensure_appointment_schema()
    record = appointment_patient_record(request.form if request.method == "POST" else request.args)
    if request.method == "POST":
        if record.prescription_data:
            return jsonify(error="Une demande est déjà enregistrée. Consultez la demande existante."), 409
        try:
            filename, mimetype, payload = read_prescription_upload()
            if mimetype != "application/pdf":
                raise ValueError("Choisissez une demande au format PDF (10 Mo maximum).")
            reader = PdfReader(BytesIO(payload), strict=True)
            if reader.is_encrypted or not 1 <= len(reader.pages) <= 200:
                raise ValueError("Utilisez un PDF non protégé contenant de 1 à 200 pages.")
        except (ValueError, PdfReadError, OSError, RecursionError):
            return jsonify(error="PDF invalide, protégé ou trop volumineux. Maximum : 10 Mo et 200 pages."), 400
        model = type(record)
        identity = model.id == record.id if isinstance(record, Appointment) else model.starts_at == record.starts_at
        try:
            changed = db.session.execute(update(model).where(identity, model.prescription_data.is_(None)).values(
                prescription_filename=filename, prescription_mimetype=mimetype, prescription_data=payload))
            if not changed.rowcount:
                db.session.rollback()
                return jsonify(error="Une demande a déjà été ajoutée. Rouvrez le dossier pour la consulter."), 409
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return jsonify(error="La demande n’a pas été enregistrée. Réessayez."), 503
        return jsonify(ok=True, prescription=private_prescription_links(record))
    if not record.prescription_data:
        abort(404)
    allowed = {"application/pdf", "image/jpeg", "image/png", "image/webp"}
    mimetype = record.prescription_mimetype if record.prescription_mimetype in allowed else "application/octet-stream"
    response = app.response_class(record.prescription_data, mimetype=mimetype)
    filename = secure_filename(record.prescription_filename or "demande.pdf")
    disposition = "inline" if request.args.get("inline") == "1" and mimetype in allowed else "attachment"
    response.headers["Content-Disposition"] = f'{disposition}; filename="{filename}"'
    response.headers["X-Content-Type-Options"] = "nosniff"
    # A CSP sandbox blocks the built-in PDF viewer in some browsers. Restrict
    # framing instead; validated PDFs/images are never served as HTML.
    response.headers["Content-Security-Policy"] = "frame-ancestors 'self'; base-uri 'none'"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    return response


@app.route("/admin/appointments/report", methods=["GET", "POST"])
def admin_saved_radiology_report():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect
    if request.method == "POST" and not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    ensure_appointment_schema()
    key, patient_name, starts_at, examination = appointment_report_context(
        request.form if request.method == "POST" else request.args)
    report = AppointmentReport.query.filter_by(context_key=key).first()
    if request.method == "GET":
        return jsonify(appointment_date=starts_at.date().isoformat(),
            radiologists=report_radiologists() if AGENDA_ONLY else [],
            email_enabled=bool(active_gmail_connection()) or report_mail_configured(), report=None if report is None else {
            "report_text": report.report_text, "report_date": report.report_date.isoformat(),
            "radiologist": report.radiologist, "revision": report.revision,
            "updated_at": report.updated_at.isoformat() + "Z"})
    report_text = (request.form.get("report_text") or "").strip()
    radiologist = (request.form.get("radiologist") or "").strip()
    try:
        report_date = date.fromisoformat(request.form.get("report_date", ""))
    except ValueError:
        return jsonify(error="Indiquez une date de compte rendu valide."), 400
    if not report_text or len(report_text) > 50000 or len(radiologist) > 255:
        return jsonify(error="Saisissez le compte rendu (50 000 caractères maximum)."), 400
    # A timed-out request may already have committed. Retrying the identical
    # content is safe; never overwrite another editor's different revision.
    if report and (report.report_text, report.report_date, report.radiologist) == (report_text, report_date, radiologist):
        return jsonify(ok=True, revision=report.revision, updated_at=report.updated_at.isoformat() + "Z")
    if request.form.get("revision", type=int) != (report.revision if report else 0):
        return jsonify(error="Ce compte rendu a été modifié dans une autre fenêtre. Copiez votre texte puis rouvrez le patient pour charger la dernière version."), 409
    if report is None:
        report = AppointmentReport(context_key=key)
        db.session.add(report)
    report.patient_name, report.starts_at, report.examination = patient_name, starts_at, examination
    report.report_date, report.report_text, report.radiologist = report_date, report_text, radiologist
    report.updated_at = datetime.utcnow()
    try:
        db.session.commit()
    except (IntegrityError, StaleDataError):
        db.session.rollback()
        return jsonify(error="Le compte rendu a changé. Copiez votre texte puis rouvrez le patient."), 409
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify(error="L’enregistrement a échoué. Votre texte reste dans le panneau : réessayez."), 503
    return jsonify(ok=True, revision=report.revision, updated_at=report.updated_at.isoformat() + "Z")


@app.post("/admin/appointments/report/email")
def admin_email_radiology_report():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    gmail = active_gmail_connection()
    if not gmail and not report_mail_configured():
        return jsonify(error="L’envoi par e-mail n’est pas encore activé."), 503
    ensure_appointment_schema()
    key, _, _, _ = appointment_report_context(request.form)
    report = AppointmentReport.query.filter_by(context_key=key).first()
    if not report or request.form.get("revision", type=int) != report.revision:
        return jsonify(error="Enregistrez la dernière version du compte rendu avant l’envoi."), 409
    recipient = (request.form.get("recipient") or "").strip()
    attempt = request.form.get("email_attempt", "")
    if len(recipient) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", recipient):
        return jsonify(error="Indiquez une adresse e-mail valide."), 400
    if not re.fullmatch(r"[a-zA-Z0-9-]{16,64}", attempt):
        abort(400)
    pdf = create_radiology_report_pdf(patient_name=report.patient_name,
        examination=report.examination, starts_at=report.starts_at,
        report_date=report.report_date, report_text=report.report_text,
        radiologist=report.radiologist, practice_address=APPOINTMENT_PRACTICE_ADDRESS)
    delivery_key = hashlib.sha256(f"{key}:{report.revision}:{recipient}:{attempt}".encode()).hexdigest()
    try:
        if gmail:
            send_gmail_report(connection=gmail, secret=app.secret_key,
                              recipient=recipient, pdf=pdf, message_key=delivery_key)
        else:
            send_report_pdf(recipient=recipient, pdf=pdf, idempotency_key=delivery_key)
    except ReportMailError as error:
        return jsonify(error=str(error)), 502
    return jsonify(ok=True, message="Le compte rendu PDF a été confié au service d’envoi pour " + recipient + ".")


@app.post("/admin/appointments/report/pdf")
def admin_radiology_report_pdf():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    ensure_appointment_schema()
    _, patient_name, starts_at, examination = appointment_report_context(request.form)
    report_text = (request.form.get("report_text") or "").strip()
    radiologist = (request.form.get("radiologist") or "").strip()
    try:
        report_date = date.fromisoformat(request.form.get("report_date", ""))
    except ValueError:
        return jsonify(error="Indiquez une date de compte rendu valide."), 400
    if not report_text or len(report_text) > 50000 or len(radiologist) > 255:
        return jsonify(error="Saisissez le compte rendu (50 000 caractères maximum)."), 400
    payload = create_radiology_report_pdf(patient_name=patient_name,
        examination=examination,
        starts_at=starts_at, report_date=report_date, report_text=report_text,
        radiologist=radiologist, practice_address=APPOINTMENT_PRACTICE_ADDRESS)
    response = make_response(payload)
    response.headers["Content-Type"] = "application/pdf"
    filename = secure_filename(f"compte-rendu-{patient_name}-{report_date.isoformat()}.pdf")
    response.headers["Content-Disposition"] = f'inline; filename="{filename}"'
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/admin/appointments/<int:appointment_id>/prescription")
def admin_download_appointment_prescription(appointment_id):
    """Return a prescription only to an authenticated administrator."""
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect

    ensure_appointment_schema()
    appointment = db.session.get(Appointment, appointment_id)
    if appointment is None or not appointment.prescription_data:
        abort(404)

    filename = secure_filename(
        appointment.prescription_filename or f"voorschrift-{appointment.id}"
    )
    response = app.response_class(
        appointment.prescription_data,
        mimetype=appointment.prescription_mimetype or "application/octet-stream",
    )
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.post("/admin/appointments/<int:appointment_id>/cancel")
def admin_cancel_appointment(appointment_id):
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)

    ensure_appointment_schema()
    appointment = db.session.get(Appointment, appointment_id)
    week_date = (request.form.get("week_date") or "").strip()
    if appointment is None:
        return redirect(url_for(
            "admin_appointments",
            date=week_date,
            error=l10n(
                "Deze afspraak bestaat niet meer.",
                "This appointment no longer exists.",
                "Ce rendez-vous n'existe plus.",
            ),
        ))

    db.session.delete(appointment)
    AppointmentHold.query.filter_by(starts_at=appointment.starts_at).delete()
    db.session.commit()
    if AGENDA_ONLY:
        wake_calendar_worker()
    return redirect(url_for(
        "admin_appointments",
        date=week_date,
        success=l10n(
            "De afspraak is geannuleerd en het tijdstip is opnieuw beschikbaar.",
            "The appointment has been cancelled and the time is available again.",
            "Le rendez-vous a été annulé et le créneau est à nouveau disponible.",
        ),
    ))


@app.route("/admin/users")
def admin_users():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect

    ensure_login_event_schema()
    users = User.query.order_by(User.created_at.desc(), User.id.desc()).all()
    login_events = (
        LoginEvent.query
        .order_by(LoginEvent.logged_in_at.desc())
        .limit(200)
        .all()
    )
    return render_template(
        "admin_users.html",
        users=users,
        login_events=login_events,
        deletable_user_ids={
            user.id for user in users
            if (user.email or "").strip().lower() in ACCOUNT_CLEANUP_EMAILS
        },
    )


@app.post("/admin/users/<int:user_id>/delete")
def admin_delete_user(user_id):
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect

    user = db.session.get(User, user_id)
    if user is None:
        abort(404)
    if (user.email or "").strip().lower() not in ACCOUNT_CLEANUP_EMAILS:
        abort(403)

    db.session.delete(user)
    db.session.commit()
    return redirect(url_for("admin_users"))


@app.route("/admin/database")
def admin_database():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect

    rows = get_question_overview_rows()
    search_query = (request.args.get("q") or "").strip()
    category_filter = (request.args.get("category") or "").strip()
    correct_filter = (request.args.get("correct") or "").strip().upper()
    table_filter = (request.args.get("table") or "all").strip().lower()
    available_categories = sorted({
        row.get("category", "")
        for row in rows
        if row.get("category")
    })

    if search_query:
        needle = normalize_text_answer(search_query)
        rows = [
            row for row in rows
            if needle in normalize_text_answer(" ".join(
                str(row.get(field) or "")
                for field in (
                    "qid", "category", "text", "answer_a", "answer_b",
                    "answer_c", "answer_d", "filename",
                )
            ))
        ]
    if category_filter:
        rows = [
            row for row in rows
            if normalize_category(row.get("category")) == normalize_category(category_filter)
        ]
    if correct_filter in {"A", "B", "C", "D"}:
        rows = [
            row for row in rows
            if (row.get("correct_choice") or "").upper() == correct_filter
        ]

    anatomy_rows = [row for row in rows if is_anatomy_category_name(row.get("category"))]
    physics_rows = [row for row in rows if normalize_category(row.get("category")) == "physics"]
    if table_filter == "anatomy":
        physics_rows = []
    elif table_filter == "physics":
        anatomy_rows = []

    return render_template(
        "admin_database.html",
        anatomy_rows=anatomy_rows,
        physics_rows=physics_rows,
        question_count=len(anatomy_rows) + len(physics_rows),
        available_categories=available_categories,
        filters={
            "q": search_query,
            "category": category_filter,
            "correct": correct_filter,
            "table": table_filter,
        },
    )


@app.route("/admin/questions/save-answer", methods=["POST"])
@login_required
def admin_save_question_answer():
    if not user_has_admin_access(current_user):
        return jsonify({"error": "Forbidden"}), 403

    payload = request.get_json(silent=True) or {}
    qid = (payload.get("qid") or "").strip()
    category = (payload.get("category") or "").strip()
    text = (payload.get("text") or "").strip()
    image_url = (payload.get("image_url") or "").strip() or None
    answer_text = (payload.get("answer") or "").strip()
    answer_values = [
        (value or "").strip()
        for value in (payload.get("answers") or [])
    ]
    correct_choice = (payload.get("correct_choice") or "").strip().upper()

    if not category:
        return jsonify({"error": "Category is required."}), 400
    if not answer_text and not any(answer_values):
        return jsonify({"error": "At least one answer is required."}), 400
    if any(answer_values) and correct_choice not in {"A", "B", "C", "D"}:
        return jsonify({"error": "Please choose the correct answer."}), 400

    try:
        question = upsert_question_answer(
            qid=qid,
            category=category,
            text=text or STANDARD_IMAGE_PROMPT,
            image_url=image_url,
            answer_text=answer_text,
            answer_values=answer_values,
            correct_choice=correct_choice,
        )
    except Exception as exc:
        db.session.rollback()
        return jsonify({"error": f"Could not save answer: {exc}"}), 500

    return jsonify({
        "ok": True,
        "qid": question.qid,
        "answers": [question.a, question.b, question.c, question.d],
        "correct_choice": question.correct,
    })


@app.route("/admin/questions/new", methods=["GET", "POST"])
def admin_new_question():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect

    error = None
    success = None
    image_choices = list_existing_image_choices()
    form_data = get_admin_question_form_data(
        qid=(request.args.get("qid") or "").strip() or None,
        image_url=(request.args.get("image_url") or "").strip() or None,
        category=(request.args.get("category") or "").strip() or None,
    )

    if request.method == "POST":
        form_data = {
            "qid": (request.form.get("qid") or "").strip(),
            "category": (request.form.get("category") or "").strip(),
            "text": (request.form.get("text") or "").strip(),
            "a": (request.form.get("a") or "").strip(),
            "b": (request.form.get("b") or "").strip(),
            "c": (request.form.get("c") or "").strip(),
            "d": (request.form.get("d") or "").strip(),
            "image_url": (request.form.get("image_url") or "").strip(),
            "existing_image_url": (request.form.get("existing_image_url") or "").strip(),
            "correct_choice": (request.form.get("correct_choice") or "").strip().upper(),
        }
        category = form_data["category"]
        text = form_data["text"]
        correct_choice = form_data["correct_choice"]

        option_map = {
            "a": form_data["a"],
            "b": form_data["b"],
            "c": form_data["c"],
            "d": form_data["d"],
        }
        option_map_upper = {key.upper(): value for key, value in option_map.items()}

        submitted_qid = form_data["qid"]
        image_url = form_data["image_url"] or form_data["existing_image_url"] or None
        existing_question = None

        if submitted_qid and not submitted_qid.startswith("IMG"):
            existing_question = Question.query.filter_by(qid=submitted_qid).first()
        if existing_question is None and image_url:
            existing_question = Question.query.filter_by(category=category, image_url=image_url).first()

        if not text and image_url:
            text = STANDARD_IMAGE_PROMPT
            form_data["text"] = text

        if not category or not text:
            error = "Category and question text are required."
        elif not option_map["a"]:
            error = "Please provide the correct answer."
        elif correct_choice not in {"A", "B", "C", "D"}:
            error = "Please choose the correct answer option."
        elif not option_map_upper.get(correct_choice):
            error = "The selected correct answer must have text."
        else:
            if existing_question is None:
                existing_question = Question(
                    qid=get_next_qid(),
                    category=category,
                    text=text,
                    a=option_map["a"],
                    b=option_map["b"],
                    c=option_map["c"],
                    d=option_map["d"],
                    correct=correct_choice,
                    image_url=image_url,
                )
                db.session.add(existing_question)
            else:
                existing_question.category = category
                existing_question.text = text
                existing_question.a = option_map["a"]
                existing_question.b = option_map["b"]
                existing_question.c = option_map["c"]
                existing_question.d = option_map["d"]
                existing_question.correct = correct_choice
                existing_question.image_url = image_url

            db.session.commit()
            success = f"Question {existing_question.qid} saved."
            form_data = get_admin_question_form_data(qid=existing_question.qid)

    return render_template(
        "admin_new_question.html",
        error=error,
        success=success,
        image_choices=image_choices,
        form_data=form_data,
        standard_image_prompt=STANDARD_IMAGE_PROMPT,
    )


@app.route("/admin/questions/import-images", methods=["GET", "POST"])
def admin_import_images():
    admin_redirect = admin_required()
    if admin_redirect:
        return admin_redirect

    error = None
    success = None
    imported_questions = []

    if request.method == "POST":
        category = (request.form.get("category") or "").strip()
        answer_key = parse_answer_key(request.form.get("answer_key") or "")
        files = [file for file in request.files.getlist("images") if file and file.filename]
        existing_folder = (request.form.get("existing_folder") or "").strip()

        if not category:
            error = "Category is required."
        else:
            try:
                if files:
                    for file in files:
                        filename = secure_filename(file.filename or "")
                        if not filename or not is_supported_image(filename):
                            continue

                        image_url = save_question_image(file, category)
                        if Question.query.filter_by(category=category, image_url=image_url).first():
                            continue
                        correct = answer_key.get(filename, "A")
                        qid = get_next_qid()
                        question = Question(
                            qid=qid,
                            category=category,
                            text=STANDARD_IMAGE_PROMPT,
                            a=build_structure_title(filename),
                            b="",
                            c="",
                            d="",
                            correct="T",
                            image_url=image_url,
                        )
                        db.session.add(question)
                        imported_questions.append({
                            "qid": qid,
                            "filename": filename,
                            "correct": correct,
                            "image_url": image_url,
                        })
                else:
                    image_paths = list_existing_image_files(existing_folder or "static/images")

                    for path in image_paths:
                        filename = os.path.basename(path)
                        relative_path = os.path.relpath(path, app.static_folder).replace(os.sep, "/")
                        image_url = f"/static/{relative_path}"
                        if Question.query.filter_by(category=category, image_url=image_url).first():
                            continue
                        correct = answer_key.get(filename, "A")
                        qid = get_next_qid()
                        question = Question(
                            qid=qid,
                            category=category,
                            text=STANDARD_IMAGE_PROMPT,
                            a=build_structure_title(filename),
                            b="",
                            c="",
                            d="",
                            correct="T",
                            image_url=image_url,
                        )
                        db.session.add(question)
                        imported_questions.append({
                            "qid": qid,
                            "filename": filename,
                            "correct": correct,
                            "image_url": image_url,
                        })

                if not imported_questions:
                    raise ValueError("No supported image files were found.")

                db.session.commit()

                defaulted = sum(1 for item in imported_questions if item["filename"] not in answer_key)
                success = (
                    f"Imported {len(imported_questions)} image question(s). "
                    f"{defaulted} used the default correct answer A."
                )
            except Exception as exc:
                db.session.rollback()
                error = f"Import failed: {exc}"

    return render_template(
        "admin_import_images.html",
        error=error,
        success=success,
        imported_questions=imported_questions,
    )


# -------------------------
# Auth
# -------------------------

@app.post("/auth/google/start")
def google_login_start():
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    if not google_oauth_configured():
        return redirect(url_for("login", google_error="La connexion Google doit d’abord être configurée pour ce site."))
    if current_user.is_authenticated and not user_has_admin_access(current_user):
        abort(403)
    ensure_appointment_schema()
    force_consent = session.pop("google_force_consent", False)
    prompt = "consent" if force_consent or current_user.is_authenticated or GmailConnection.query.first() is None else "select_account"
    nonce = secrets.token_urlsafe(32)
    flow = google_flow()
    authorization_url, state = flow.authorization_url(
        access_type="offline", prompt=prompt, nonce=nonce)
    session["google_reporting_oauth"] = {
        "state": state, "nonce": nonce, "verifier": flow.code_verifier,
        "started": datetime.now(ZoneInfo("UTC")).timestamp(),
        "user_id": current_user.id if current_user.is_authenticated else None,
    }
    return redirect(authorization_url)


@app.post("/auth/google/calendar/start")
def google_calendar_start():
    denied = admin_required()
    if denied:
        return denied
    if not AGENDA_ONLY:
        abort(404)
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    if not google_oauth_configured():
        return redirect(url_for("admin_appointments", error="La connexion Google n’est pas encore configurée.",
                                _anchor="google-calendar"))
    ensure_appointment_schema()
    connection = calendar_connection()
    if connection is not None and connection.user_id != current_user.id:
        abort(403)
    nonce = secrets.token_urlsafe(32)
    flow = google_flow(scopes=CALENDAR_SCOPES)
    authorization_url, state = flow.authorization_url(
        access_type="offline", prompt="consent", include_granted_scopes="false",
        nonce=nonce, login_hint=current_user.email)
    session["google_reporting_oauth"] = {
        "state": state, "nonce": nonce, "verifier": flow.code_verifier, "calendar": True,
        "started": datetime.now(ZoneInfo("UTC")).timestamp(), "user_id": current_user.id,
    }
    return redirect(authorization_url)


@app.post("/admin/appointments/google-calendar/pause")
def google_calendar_pause():
    denied = admin_required()
    if denied:
        return denied
    if not AGENDA_ONLY:
        abort(404)
    if not secrets.compare_digest(request.form.get("csrf_token", ""), agenda_token()):
        abort(400)
    ensure_appointment_schema()
    connection = calendar_connection()
    if connection is None or connection.user_id != current_user.id:
        abort(403)
    connection.encrypted_refresh_token = None
    # Preserve recovery state if Google may already have created the calendar.
    if connection.status not in {"creating", "creation_unknown"}:
        connection.status = "paused"
    db.session.commit()
    return redirect(url_for("admin_appointments", date=request.form.get("week_date"), _anchor="google-calendar"))


@app.get("/auth/google/callback")
def google_login_callback():
    pending = session.pop("google_reporting_oauth", None)
    if (not pending or not google_oauth_configured()
            or datetime.now(ZoneInfo("UTC")).timestamp() - pending["started"] > 600
            or not secrets.compare_digest(request.args.get("state", ""), pending["state"])):
        abort(400)
    calendar = pending.get("calendar") is True
    if calendar and (not AGENDA_ONLY or not user_has_admin_access(current_user)
                     or current_user.id != pending["user_id"]):
        abort(403)
    target = "admin_appointments" if current_user.is_authenticated else "login"
    def fail(message):
        query = {"error" if target == "admin_appointments" else "google_error": message}
        if calendar:
            query["_anchor"] = "google-calendar"
        return redirect(url_for(target, **query))
    if request.args.get("error") or not request.args.get("code"):
        return fail("Connexion Google annulée. Vous pouvez réessayer.")
    try:
        flow_options = {"scopes": CALENDAR_SCOPES} if calendar else {}
        flow = google_flow(state=pending["state"], verifier=pending["verifier"], **flow_options)
        flow.fetch_token(code=request.args["code"], timeout=20)
        credentials = flow.credentials
        claims = verified_google_identity(credentials, pending["nonce"])
        email = (claims.get("email") or "").strip().lower()
        user = User.query.filter(func.lower(User.email) == email).first()
        if not user or not is_admin_email(email):
            return fail("Ce compte Google n’est pas autorisé dans l’environnement interne.")
        if pending["user_id"] is not None and (not current_user.is_authenticated or user.id != pending["user_id"] or current_user.id != user.id):
            return fail("Connectez le compte Google correspondant à votre compte administrateur.")
        if calendar:
            granted = credentials.granted_scopes if credentials.granted_scopes is not None else credentials.scopes
            if CALENDAR_SCOPE not in (granted or ()) or not credentials.refresh_token:
                return fail("Autorisez la création et la gestion de l’agenda WIRC pour activer la synchronisation.")
            ensure_appointment_schema()
            encrypted = token_cipher(app.secret_key).encrypt(credentials.refresh_token.encode()).decode()
            try:
                store_calendar_consent(user_id=user.id, email=email, subject=claims["sub"],
                                       encrypted_refresh_token=encrypted)
            except CalendarError:
                return fail("Reconnectez le compte Google qui a créé l’agenda WIRC.")
            return redirect(url_for("admin_appointments", success="Google Agenda connecté. Synchronisation en cours.",
                                    _anchor="google-calendar"))
        if GMAIL_SCOPE not in (credentials.granted_scopes or credentials.scopes or []):
            session["google_force_consent"] = True
            return fail("Autorisez l’envoi Gmail pour connecter ce compte, puis réessayez.")
        ensure_appointment_schema()
        connection = db.session.get(GmailConnection, user.id)
        if connection and connection.google_subject != claims["sub"]:
            return fail("Ce compte Google ne correspond pas à la connexion enregistrée.")
        if connection is None and not credentials.refresh_token:
            session["google_force_consent"] = True
            return fail("Autorisez l’envoi Gmail pour connecter ce compte, puis réessayez.")
        if connection is None:
            connection = GmailConnection(user_id=user.id)
            db.session.add(connection)
        connection.email, connection.google_subject = email, claims["sub"]
        if credentials.refresh_token:
            connection.encrypted_refresh_token = token_cipher(app.secret_key).encrypt(credentials.refresh_token.encode()).decode()
        connection.updated_at = datetime.utcnow()
        user.last_login_at = datetime.utcnow()
        db.session.commit()
        login_user(user)
        record_login_event(user)
    except Exception:
        db.session.rollback()
        return fail("La connexion Google n’a pas pu être finalisée. Réessayez ou utilisez votre mot de passe.")
    return redirect(url_for("admin_appointments", success="Connexion Google et Gmail établie pour " + email + "."))


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("home"))

    error = (request.args.get("google_error") or "").strip() or None
    field_errors = {}
    next_url = safe_redirect_target(request.args.get("next"), "home")
    submitted_email = ""

    if request.method == "POST":
        submitted_email = (request.form.get("email") or "").strip()
        email = submitted_email.lower()
        password = request.form.get("password") or ""

        user = User.query.filter_by(email=email).first()

        if not email:
            field_errors["email"] = l10n(
                "Vul je e-mailadres in.",
                "Enter your email address.",
                "Saisissez votre adresse e-mail.",
            )
        elif not user or not user.check_password(password):
            field_errors["password"] = tr("Incorrect email or password.")
        elif reception.secretary(user):
            ensure_appointment_schema()
            grant=reception.grant_for(user)
            db.session.refresh(user)
            if grant and user.check_password(password):
                session.clear()
                session['reception_generation']=grant.generation
                record_login_event(user)
                login_user(user)
                return redirect(url_for('reception_password' if grant.expires else 'reception_day'))
            field_errors["password"]="Accès inactif ou code expiré."
        elif AGENDA_ONLY and not user_has_admin_access(user):
            field_errors["password"] = "Ce compte n’est pas autorisé dans l’environnement interne."
        else:
            sync_user_admin_flag(user)
            user.last_login_at = datetime.utcnow()
            db.session.commit()
            record_login_event(user)
            login_user(user)
            return redirect(next_url)

    return render_template(
        "login.html",
        error=error,
        errors=field_errors,
        next=next_url,
        submitted_email=submitted_email,
        google_oauth_ready=google_oauth_configured(),
        csrf_token=agenda_token(),
    )


@app.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for("home"))

    error = None
    field_errors = {}
    form_data = {
        "name": "",
        "university": "",
        "email": "",
    }

    if request.method == "POST":
        form_data = {
            "name": (request.form.get("name") or "").strip(),
            "university": (request.form.get("university") or "").strip(),
            "email": (request.form.get("email") or "").strip().lower(),
        }
        name = form_data["name"]
        university = form_data["university"]
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""

        if not name:
            field_errors["name"] = l10n("Vul je naam in.", "Enter your name.", "Saisissez votre nom.")
        if not university:
            field_errors["university"] = l10n("Vul je universiteit in.", "Enter your university.", "Saisissez votre université.")
        if not email:
            field_errors["email"] = l10n("Vul je e-mailadres in.", "Enter your email address.", "Saisissez votre adresse e-mail.")
        if len(password) < 8:
            field_errors["password"] = l10n(
                "Gebruik minstens 8 tekens.",
                "Use at least 8 characters.",
                "Utilisez au moins 8 caractères.",
            )
        if password != confirm_password:
            field_errors["confirm_password"] = tr("Passwords do not match.")
        if email and User.query.filter_by(email=email).first():
            field_errors["email"] = l10n(
                "Dit e-mailadres is al geregistreerd.",
                "This email address is already registered.",
                "Cette adresse e-mail est déjà enregistrée.",
            )

        if not field_errors:
            user = User(
                name=name,
                university=university,
                email=email,
                is_admin=is_admin_email(email),
            )
            user.set_password(password)
            db.session.add(user)
            db.session.commit()
            user.last_login_at = datetime.utcnow()
            db.session.commit()
            record_login_event(user)
            login_user(user)
            return redirect(url_for("registration_success"))

    return render_template(
        "register.html",
        error=error,
        errors=field_errors,
        form_data=form_data,
    )


@app.route("/registration-success")
@login_required
def registration_success():
    return render_template("registration_success.html")


@app.route("/logout")
@login_required
def logout():
    language = get_current_language()
    logout_user()
    session.clear()
    session["language"] = language
    return redirect(url_for("login"))


# -------------------------
# Main
# -------------------------

register_historical_dossiers(app, admin_required=admin_required, ensure_schema=ensure_appointment_schema,
    csrf_token=agenda_token, now=agenda_now, valid_name=is_valid_patient_name,
    practice_address=APPOINTMENT_PRACTICE_ADDRESS, all_patient_rows=all_internal_patient_rows)

register_appointment_moves(app, admin_required=desk_required, ensure_schema=ensure_appointment_schema,
    queue_confirmation=queue_move_confirmation if AGENDA_ONLY else None, wake_mail=wake_booking_alert_worker,
    csrf_token=agenda_token, now=lambda: agenda_now(), parse_slot=parse_appointment_slot,
    slot_open=appointment_slot_is_open, claim_slot=claim_agenda_slot, record_key=appointment_report_key)

register_appointment_trash(app, admin_required=desk_required, ensure_schema=ensure_appointment_schema,
    csrf_token=agenda_token, now=agenda_now, claim_slot=claim_agenda_slot, record_key=appointment_report_key)

def billing_gmail():
    if not reception.secretary():
        return active_gmail_connection()
    grant=reception.grant_for(current_user)
    if not google_oauth_configured() or not grant or not grant.sender_id:
        return None
    owner=db.session.get(User,grant.sender_id)
    connection=db.session.get(GmailConnection,grant.sender_id)
    if owner and user_has_admin_access(owner) and connection and connection.email.lower()==owner.email.lower():
        return connection


if AGENDA_ONLY:
    register_patient_cancellations(app, ensure_schema=ensure_appointment_schema, csrf_token=agenda_token,
                                   queue_alert=queue_cancellation_alert, wake_mail=wake_booking_alert_worker,
                                   now=lambda: agenda_now(), record_key=appointment_report_key)

reception.register_access(app,admin_required,agenda_token,ensure_appointment_schema)
register_internal_invoices(app,exam_labels=PUBLIC_APPOINTMENT_LABELS,slots=bookable_appointment_slots,admin_required=desk_required,ensure_schema=ensure_appointment_schema,
    csrf_token=agenda_token,now=agenda_now,record_key=appointment_report_key,
    gmail_connection=billing_gmail,
    send_invoice=lambda **kwargs:send_gmail_invoice(**kwargs))


def initialize_database_schema():
    with app.app_context():
        db.create_all()
        ensure_quiz_attempt_schema()
        ensure_user_profile_schema()
        ensure_question_progress_schema()
        ensure_performance_indexes()
        enforce_admin_accounts()
        db.engine.dispose()


# Render already has the production schema. Avoid blocking every web deploy on
# DDL locks before Gunicorn can serve its health check.
if not os.environ.get("RENDER") or os.environ.get("RUN_STARTUP_MIGRATIONS") == "1":
    initialize_database_schema()

if AGENDA_ONLY and os.environ.get("RENDER") and google_oauth_configured():
    start_booking_alert_worker(app, user_has_admin_access, agenda_now)
    start_calendar_worker(app, user_has_admin_access, agenda_now)

if __name__ == "__main__":
    app.run(debug=True)

"""Application configuration loaded from environment variables."""

import json
import logging
import os
import sys
from datetime import datetime as dt
from urllib.parse import urljoin

# -- STARS API -----------------------------------------------------------------
STARS_URI = os.environ["STARS_URI"]
STARS_API_KEY = os.environ["STARS_API_KEY"]
STARS_ORG_UNIT_ID = os.environ["STARS_ORG_UNIT_ID"]

# -- Database (Firestore collection names) ------------------------------------
DATABASE_NOTIFICATIONS_COLLECTION = os.environ["DATABASE_NOTIFICATIONS_COLLECTION"]
DATABASE_NOTIFICATION_BATCHES_COLLECTION = os.environ[
    "DATABASE_NOTIFICATION_BATCHES_COLLECTION"
]

# -- Email (Resend) -----------------------------------------------------------
RESEND_API_KEY = os.environ["RESEND_API_KEY"]
EMAIL_FROM = os.environ["EMAIL_FROM"]
# Linked from roster emails, so people land straight on the roster.
ROSTER_URL = os.environ["ROSTER_URL"]

# -- Application ---------------------------------------------------------------
EXPIRY_WARNING_DAYS = int(os.environ["EXPIRY_WARNING_DAYS"])
LOG_LEVEL = os.environ["LOG_LEVEL"]
CLOUD_TASKS_QUEUE_PATH = os.environ["CLOUD_TASKS_QUEUE_PATH"]

# -- Cloud Tasks ---------------------------------------------------------------
CLOUD_TASKS_TARGET_URL = os.environ["CLOUD_TASKS_TARGET_URL"]
# Codes and change emails, so neither waits behind expiry emails.
CLOUD_TASKS_SIGNIN_QUEUE_PATH = os.environ["CLOUD_TASKS_SIGNIN_QUEUE_PATH"]
# The only account whose Google tokens may run scheduled jobs and queued tasks
JOBS_SERVICE_ACCOUNT = os.environ["JOBS_SERVICE_ACCOUNT"]
# Our own address so a token made for some other service is turned away
JOBS_AUDIENCE = urljoin(CLOUD_TASKS_TARGET_URL, "/").rstrip("/")
CLOUD_TASKS_DISPATCH_DELAY_SECONDS = int(
    os.environ["CLOUD_TASKS_DISPATCH_DELAY_SECONDS"]
)
EXPIRY_OPT_OUTS_COLLECTION = "expiry_opt_outs"

# -- Roster --------------------------------------------------------------------
ROSTER_PEOPLE_COLLECTION = "roster_people"
ROSTER_CODES_COLLECTION = "roster_codes"
ROSTER_SESSIONS_COLLECTION = "roster_sessions"
ROSTER_CODE_REQUESTS_COLLECTION = "roster_code_requests"
# The rest of the roster is kept beside the squadron's flight logs
# TODO: Make this configurable for multiple squadrons.
_ROSTER_HOME = "units/661vgs"
ROSTER_MONTHS_COLLECTION = f"{_ROSTER_HOME}/roster_months"
ROSTER_COURSES_COLLECTION = f"{_ROSTER_HOME}/roster_courses"
ROSTER_AVAILABILITY_COLLECTION = f"{_ROSTER_HOME}/roster_availability"
ROSTER_CHANGES_COLLECTION = f"{_ROSTER_HOME}/roster_changes"
ROSTER_DAYS_COLLECTION = f"{_ROSTER_HOME}/roster_days"
ROSTER_DAY_EDITS_COLLECTION = f"{_ROSTER_HOME}/roster_day_edits"
ROSTER_HISTORY_DAYS = 730
ROSTER_CODE_TTL_MINUTES = 30
ROSTER_CODE_MAX_ATTEMPTS = 5
ROSTER_CODE_REQUESTS_PER_HOUR = 3
ROSTER_SESSION_HOURS = 12
ROSTER_REMEMBER_DEVICE_DAYS = 30
ROSTER_FREEZE_DAYS = 14
# Admins are emailed about changes once none has come in for this long.
ROSTER_CHANGES_QUIET_MINUTES = 15
# The STARS currency held by DS/DE, called FSC / FLAC.
ROSTER_DUTY_CURRENCY_ID = 20417
# STARS currencies: 31 Day Check (Grade 2) for G2; Last Flew (31D) and CofC for G1.
ROSTER_G2_CURRENCY_ID = 22420
ROSTER_G1_CURRENCY_IDS = (19950, 23255)
# Rows of the Wednesday weekend checks email in order with the top two always shown
ROSTER_CHECK_CURRENCIES = (
    (23225, "VGS Current to Fly"),
    (25055, "VGS Current to Supervise"),
    (22420, "31 Day Check (Grade 2)"),
    (19950, "Last Flew (31D)"),
    (19958, "90 Day Check"),
    (19952, "SCT PLF"),
    (23271, "Skylaunch Winching"),
    (23253, "FSIC (2 FTS)"),
    (23254, "ICC (2 FTS)"),
    (23255, "C of C (2 FTS)"),
    (19953, "FAT"),
    (19965, "CQT"),
    (20417, "FSC / FLAC"),
    (19962, "Last MAGS Provision"),
    (19963, "Last MAGS Stds"),
    (8295, "Av Med Refresher"),
    (23221, "Av Med Form"),
    (19966, "Abandon / Canopy Drill"),
    (5916, "Medical"),
    (1724, "Human Factors Trg"),
)
# Medical and Human Factors with no date are just noise so they stay out
ROSTER_CHECK_SKIP_UNDATED = frozenset({5916, 1724})
# Grouped auth rows with their name and what they cover and what counts towards them
ROSTER_CHECK_GROUPS = (
    (
        "Current to Service Aircraft",
        "AFS01, AM001, AM005, AM01, B011, 4820 and Quality Assurance Brief",
        ("AFS01", "AM001", "AM005", "AM01", "B011"),
        (17681, 1081),
    ),
    ("Current to Coordinate", "AM012, AM013, AM03", ("AM012", "AM013", "AM03"), ()),
    (
        "Current to Drive",
        "Driving Licence Summary Uploaded, Airfield Access Permit",
        (),
        (22138, 22379),
    ),
)
# Auths that get a row of their own after the groups
ROSTER_CHECK_AUTHS = ("C005", "E004")
# Reminders go out for everyone on days whose ordinal divides by this.
ROSTER_REMINDER_EVERY_DAYS = int(os.environ["ROSTER_REMINDER_EVERY_DAYS"])
if ROSTER_REMINDER_EVERY_DAYS < 1:
    raise ValueError("ROSTER_REMINDER_EVERY_DAYS must be at least 1")

# A reason on the grid is a sentence, not an essay, and it is shown to everyone.
ROSTER_COMMENT_MAX_LENGTH = 200

# -- Flight logs ---------------------------------------------------------------
# Details of each squadron by short name including its STARS number
UNITS_COLLECTION = "units"
# These live inside each squadron such as units/661vgs/sheets
LOG_SHEETS_COLLECTION = "sheets"
LOG_WEATHER_COLLECTION = "weather"
LOG_TEMPLATES_COLLECTION = "templates"
# Read the sheets again after ten minutes in case something else changed them
LOG_CACHE_SECONDS = 600
LOG_TEMPLATE_MAX_BYTES = 1_000_000

# The squadron flies to UK local time, and Cloud Run runs in UTC.
ROSTER_TIMEZONE = "Europe/London"


def configure_logging() -> None:
    """Configure application logging.

    Uses Google Cloud Logging in Cloud Run for structured JSON logs.
    Uses standard Python logging locally for readable text output.
    """
    numeric_level = getattr(logging, LOG_LEVEL.upper(), None)
    if not isinstance(numeric_level, int):
        numeric_level = logging.INFO

    is_cloud_run = os.getenv("K_SERVICE") is not None

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(numeric_level)

    if is_cloud_run:
        try:

            class CloudRunJsonFormatter(logging.Formatter):
                """JSON formatter for Cloud Run structured logging."""

                def format(self, record: logging.LogRecord) -> str:
                    log_entry = {
                        "severity": record.levelname,
                        "message": record.getMessage(),
                        "name": record.name,
                        "timestamp": dt.fromtimestamp(record.created).isoformat() + "Z",
                    }
                    if record.exc_info:
                        log_entry["exc_info"] = self.formatException(record.exc_info)
                    return json.dumps(log_entry)

            handler = logging.StreamHandler(sys.stdout)
            handler.setFormatter(CloudRunJsonFormatter())
            root_logger.addHandler(handler)
        except Exception:
            logging.basicConfig(
                level=numeric_level,
                format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
            logging.exception("Failed to initialise Cloud Logging, using console")
    else:
        logging.basicConfig(
            level=numeric_level,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

    for noisy_logger in (
        "google.cloud.firestore_v1",
        "google.auth",
        "google.api_core",
        "grpc",
        "urllib3",
    ):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)

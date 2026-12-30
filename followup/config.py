"""Settings from the environment, with .env as a fallback."""
import os
from pathlib import Path

ROOT = Path(__file__).parent.parent


def _load_env():
    path = Path(os.environ.get("ENV_FILE", ROOT / ".env"))
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


_load_env()


def _get(key, default=""):
    return os.environ.get(key) or default


AGENT_EMAIL = _get("AGENT_EMAIL").lower()
# Google shows app passwords in groups of four with spaces
AGENT_PASSWORD = _get("AGENT_PASSWORD").replace(" ", "")
SMTP_HOST = _get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(_get("SMTP_PORT", "587"))
IMAP_HOST = _get("IMAP_HOST", "imap.gmail.com")
IMAP_PORT = int(_get("IMAP_PORT", "993"))
MAIL_TLS = _get("MAIL_SECURITY", "tls") != "none"

CUSTOMER_INBOX = _get("CUSTOMER_INBOX").lower()
ONLY_CUSTOMERS = [c.strip().lower() for c in _get("ONLY_CUSTOMERS").split(",") if c.strip()]

GEMINI_API_KEY = _get("GEMINI_API_KEY")
GEMINI_MODEL = _get("GEMINI_MODEL", "gemini-3.5-flash-lite")

DAY_SECONDS = float(_get("DAY_SECONDS", "60"))
START_DATE = _get("START_DATE", "2026-12-21")
GRACE_DAYS = float(_get("GRACE_DAYS", "3"))
PORT = int(_get("PORT", "5050"))
DB_PATH = _get("DB_PATH", str(ROOT / "agent.db"))

TICK_SECONDS = 3
SEND_BATCH = 10        # emails per tick, so replies are read between batches
MAX_PROMISE_DAYS = 60    # a later promise needs a person to accept it
MAX_READ_TRIES = 3
MAX_REPLIES_PER_HOUR = 20   # from one customer, so nobody can use up the LLM quota
MAX_BUSY_TRIES = 15     # when Gemini is only busy, keep waiting for about 5 minutes
BUSY_WAIT = 20


def problems():
    """What stops the agent from sending real email safely."""
    out = []
    if not AGENT_EMAIL or not AGENT_PASSWORD:
        out.append("AGENT_EMAIL and AGENT_PASSWORD are not set")
    if not GEMINI_API_KEY:
        out.append("GEMINI_API_KEY is not set")
    if not CUSTOMER_INBOX and SMTP_HOST not in ("localhost", "127.0.0.1"):
        out.append("CUSTOMER_INBOX is not set, so emails would go to the example.com placeholders")
    if DAY_SECONDS <= 0:
        out.append("DAY_SECONDS must be above 0")
    return out

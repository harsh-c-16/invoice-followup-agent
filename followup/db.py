"""SQLite storage. Everything the agent knows is here, so a restart loses nothing."""
import csv
import sqlite3
import threading
import time

from . import config

# The agent loop and the web page both change invoices. Every change holds this lock.
LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS invoices (
  invoice_no TEXT PRIMARY KEY, customer TEXT, contact_name TEXT, email TEXT,
  invoice_date TEXT, due_date TEXT, amount INTEGER, outstanding INTEGER,
  status TEXT DEFAULT 'chasing', reason TEXT DEFAULT '',
  round INTEGER DEFAULT 1,       -- goes up each time chasing restarts
  next_step INTEGER DEFAULT 0,   -- index into the playbook
  last_sent_at TEXT,
  dispute TEXT,                  -- open dispute reason, kept until a person resolves it
  claimed INTEGER,               -- amount the customer says was paid
  flag TEXT,                     -- worth a person's look, but chasing continues
  broken_promises INTEGER DEFAULT 0,
  version INTEGER DEFAULT 0      -- goes up on every change, so old browser tabs are refused
);
CREATE TABLE IF NOT EXISTS promises (
  id INTEGER PRIMARY KEY, invoice_no TEXT, date TEXT, amount INTEGER,
  state TEXT DEFAULT 'active'    -- active, kept, missed, replaced
);
CREATE TABLE IF NOT EXISTS sent (
  id INTEGER PRIMARY KEY, invoice_no TEXT, round INTEGER, step INTEGER,
  message_id TEXT UNIQUE, state TEXT, sent_at TEXT,
  UNIQUE (invoice_no, round, step)
);
CREATE TABLE IF NOT EXISTS replies (
  id INTEGER PRIMARY KEY, message_id TEXT UNIQUE, sender TEXT, subject TEXT, body TEXT,
  attachments TEXT, received_at TEXT, customer TEXT,
  hints TEXT DEFAULT '',         -- invoices named by the reply address, thread or subject
  auto INTEGER DEFAULT 0,
  state TEXT DEFAULT 'new',      -- new, done, check (needs a person), ignored
  stored_at REAL DEFAULT 0,      -- real time
  tries INTEGER DEFAULT 0, errors INTEGER DEFAULT 0, retry_after REAL DEFAULT 0, note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS reply_invoices (
  reply_id INTEGER, invoice_no TEXT, round INTEGER, type TEXT, summary TEXT
);
CREATE TABLE IF NOT EXISTS activity (
  id INTEGER PRIMARY KEY, at TEXT, real_at REAL, invoice_no TEXT, customer TEXT,
  kind TEXT, text TEXT, reason TEXT
);
"""


def connect():
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def customer_address(placeholder):
    if not config.CUSTOMER_INBOX:
        return placeholder.lower()
    local, domain = config.CUSTOMER_INBOX.split("@")
    return f"{local}+{placeholder.split('@')[0].lower()}@{domain}"


def init(conn, csv_path=None):
    conn.executescript(SCHEMA)
    if not conn.execute("SELECT 1 FROM invoices LIMIT 1").fetchone():
        with conn:
            load_invoices(conn, csv_path)


def load_invoices(conn, csv_path=None):
    with open(csv_path or config.ROOT / "data" / "invoices.csv", newline="") as f:
        rows = list(csv.DictReader(f))
    if config.ONLY_CUSTOMERS:
        unknown = set(config.ONLY_CUSTOMERS) - {r["customer"].lower() for r in rows}
        if unknown:
            raise SystemExit(f"ONLY_CUSTOMERS has names not in invoices.csv: {', '.join(sorted(unknown))}")
        rows = [r for r in rows if r["customer"].lower() in config.ONLY_CUSTOMERS]
    for r in rows:
        amount = int(r["amount_inr"])
        conn.execute(
            "INSERT INTO invoices (invoice_no, customer, contact_name, email, invoice_date,"
            " due_date, amount, outstanding) VALUES (?,?,?,?,?,?,?,?)",
            (r["invoice_no"], r["customer"], r["contact_name"], customer_address(r["contact_email"]),
             r["invoice_date"], r["due_date"], amount, amount))


def get(conn, key, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def put(conn, key, value):
    conn.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, str(value)))


def log(conn, at, kind, text, reason="", invoice=None, customer=None):
    if invoice is not None:
        customer = invoice["customer"]
    conn.execute("INSERT INTO activity (at, real_at, invoice_no, customer, kind, text, reason)"
                 " VALUES (?,?,?,?,?,?,?)",
                 (at.isoformat(timespec="seconds"), time.time(),
                  invoice["invoice_no"] if invoice is not None else None, customer, kind, text, reason))


def invoice(conn, invoice_no):
    return conn.execute("SELECT * FROM invoices WHERE invoice_no=?", (invoice_no,)).fetchone()


def update_invoice(conn, invoice_no, **fields):
    sets = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE invoices SET {sets}, version=version+1 WHERE invoice_no=?",
                 (*fields.values(), invoice_no))

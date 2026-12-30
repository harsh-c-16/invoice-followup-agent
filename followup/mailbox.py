"""Sends and receives real email over SMTP and IMAP."""
import imaplib
import re
import smtplib
import ssl
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser

from . import config


# ---------- sending ----------

def reply_address(invoice_no):
    """agent+inv-101@gmail.com. Replies come back to this, which tells us the invoice."""
    local, domain = config.AGENT_EMAIL.split("@")
    return f"{local}+{invoice_no.lower()}@{domain}"


def new_message_id(invoice_no):
    return make_msgid(invoice_no.lower(), config.AGENT_EMAIL.split("@")[1])


def build(to, subject, body, invoice_no, message_id, earlier=()):
    """earlier: ids of the emails already sent for this invoice, so mail apps can show them as one conversation."""
    msg = EmailMessage()
    msg["From"] = formataddr(("Accounts Receivable", config.AGENT_EMAIL))
    msg["To"] = to
    msg["Reply-To"] = reply_address(invoice_no)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = message_id
    msg["Auto-Submitted"] = "auto-generated"    # asks out-of-office responders not to answer
    if earlier:
        msg["In-Reply-To"] = earlier[-1]
        msg["References"] = " ".join(earlier)
    msg.set_content(body)
    return msg


def smtp():
    conn = smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=30)
    if config.MAIL_TLS:
        conn.starttls(context=ssl.create_default_context())    # checks the server's certificate
    conn.login(config.AGENT_EMAIL, config.AGENT_PASSWORD)
    return conn


# ---------- receiving ----------

def imap():
    if config.MAIL_TLS:
        conn = imaplib.IMAP4_SSL(config.IMAP_HOST, config.IMAP_PORT, timeout=30,
                                 ssl_context=ssl.create_default_context())
    else:
        conn = imaplib.IMAP4(config.IMAP_HOST, config.IMAP_PORT, timeout=30)
    conn.login(config.AGENT_EMAIL, config.AGENT_PASSWORD)
    return conn


def special_folder(conn, flag):
    """Name of the Sent or Junk folder, which differs by language. None if there isn't one."""
    for line in conn.list()[1]:
        if line and flag.encode() in line:
            return line.decode().split(' "/" ')[-1]
    return None


def fetch(conn, folder, folder_id, last_uid):
    """New messages as (uid, message), plus the folder id. UIDs are only valid within one folder id."""
    conn.select(folder, readonly=True)
    current = conn.response("UIDVALIDITY")[1][0].decode()
    if current != folder_id:
        last_uid = 0 if folder_id else None
    _, data = conn.uid("search", None, f"UID {(last_uid or 0) + 1}:*")
    uids = sorted(int(u) for u in data[0].split() if int(u) > (last_uid or 0))
    if last_uid is None:
        # First run: skip whatever was in the inbox before the agent existed
        return current, max(uids, default=0), []
    messages = []
    for uid in uids:
        _, parts = conn.uid("fetch", str(uid), "(BODY.PEEK[])")
        if parts and isinstance(parts[0], tuple):
            messages.append((uid, message_from_bytes(parts[0][1], policy=policy.default)))
    return current, last_uid, messages


def was_sent(message_id):
    """After a crash: did this email go out? None when the server has no Sent folder to check."""
    conn = imap()
    try:
        folder = special_folder(conn, "\\Sent")
        if folder is None:
            return None
        conn.select(folder, readonly=True)
        _, data = conn.uid("search", None, "HEADER", "Message-ID", f'"{message_id}"')
        return bool(data[0].split())
    finally:
        conn.logout()


# ---------- parsing ----------

class _Text(HTMLParser):
    """HTML to text, leaving out quoted emails."""
    def __init__(self):
        super().__init__()
        self.out, self.skip = [], []

    def handle_starttag(self, tag, attrs):
        quoted = tag == "blockquote" or "gmail_quote" in (dict(attrs).get("class") or "")
        if self.skip:
            if tag == self.skip[0]:
                self.skip.append(tag)
        elif quoted or tag in ("style", "script", "head"):
            self.skip.append(tag)
        elif tag in ("br", "p", "div", "tr", "li"):
            self.out.append("\n")

    def handle_endtag(self, tag):
        if self.skip and tag == self.skip[0]:
            self.skip.pop()

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def strip_quotes(text):
    """Only what the customer wrote. Our own email below it names the invoice and would confuse things."""
    text = text.replace("\r\n", "\n")
    text = re.split(r"^-{3,} ?(?:Original Message|Forwarded message) ?-{3,}$|^_{10,}$",
                    text, maxsplit=1, flags=re.M | re.I)[0]
    text = re.split(r"^From: .+\n(?:Sent|Date): ", text, maxsplit=1, flags=re.M)[0]
    # Mail apps wrap "On <date>, <name> wrote:" over up to three lines
    text = re.sub(r"^On [^\n]*(?:\n(?!\n)[^\n]*){0,2}?wrote:\s*$", "", text, flags=re.M)
    lines = [line for line in text.split("\n") if not line.startswith(">")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def body_text(msg):
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        content = part.get_content()
    except (LookupError, UnicodeError):     # unknown or wrong charset
        content = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    if part.get_content_type() == "text/html":
        parser = _Text()
        parser.feed(content)
        content = "".join(parser.out)
    return strip_quotes(content)


def parse(msg):
    recipients = [a.lower() for _, a in getaddresses(
        [str(v) for h in ("To", "Cc", "Delivered-To", "X-Original-To") for v in msg.get_all(h, [])])]
    auto = str(msg.get("Auto-Submitted", "no")).lower() not in ("", "no") or bool(
        msg.get("X-Autoreply") or msg.get("X-Autorespond"))
    try:
        sent_at = parsedate_to_datetime(str(msg["Date"])).timestamp()
    except (TypeError, ValueError):
        sent_at = None
    sender = parseaddr(str(msg.get("From", "")))[1].lower()
    # Our own mail provider's verdict on the sender. Only the first header is theirs, the rest can be faked.
    verdict = str((msg.get_all("Authentication-Results") or [""])[0]).lower()
    return {
        "forged": "dmarc=fail" in verdict or ("spf=fail" in verdict and "dkim=pass" not in verdict),
        "message_id": str(msg.get("Message-ID", "")).strip(),
        "sender": sender,
        "recipients": recipients,
        "subject": str(msg.get("Subject", "")),
        "references": re.findall(r"<[^<>\s]+>", f"{msg.get('In-Reply-To', '')} {msg.get('References', '')}"),
        "body": body_text(msg),
        "attachments": ", ".join(p.get_filename() or "unnamed file" for p in msg.iter_attachments()),
        "auto": auto,
        "sent_at": sent_at,
        "bounce": sender.split("@")[0] in ("mailer-daemon", "postmaster"),
        "raw_text": msg.as_string() if sender.split("@")[0] in ("mailer-daemon", "postmaster") else "",
    }

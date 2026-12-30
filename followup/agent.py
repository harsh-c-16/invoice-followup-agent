"""The agent loop: fetch replies, read them, act on them, send what is due."""
import hashlib
import json
import re
import smtplib
import time
import traceback
from datetime import datetime

from . import clock, config, db, mailbox, reader, rules


def load_playbook():
    steps = json.loads((config.ROOT / "data" / "playbook.json").read_text())["steps"]
    return sorted(steps, key=lambda s: s["day"])


# ---------- matching a reply to a customer and invoice ----------

# INV-103, inv 103, invoice 103, Invoice no. 103, invoice #103
INVOICE = r"\binv(?:oices?)?\.?\s*(?:no|num|number)?\.?\s*[:#-]?\s*(\d+)"
PUBLIC_DOMAINS = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com", "yahoo.in",
                  "yahoo.co.in", "icloud.com", "rediffmail.com", "zoho.com", "zohomail.in", "proton.me", "protonmail.com"}
OTHER_SENDER = "came to an invoice's reply address, but not from the customer's own email address"
UNKNOWN = "names an invoice, but came from an unknown address"
FORGED = "the sender's address could not be verified, it may be forged"


def base_address(address):
    """customer+tag@gmail.com -> customer@gmail.com, which is what Gmail replies from."""
    local, _, domain = address.partition("@")
    return f"{local.split('+')[0]}@{domain}"


def match(conn, mail):
    """Returns (customer, hinted invoices, note). A note means a person has to look."""
    known = {r["invoice_no"]: r for r in conn.execute("SELECT * FROM invoices")}

    def find(text):
        found = [f"INV-{n}" for n in re.findall(INVOICE, text, re.I)]
        return [n for n in dict.fromkeys(found) if n in known]

    local, domain = config.AGENT_EMAIL.split("@")
    hints = []
    for address in mail["recipients"]:
        m = re.fullmatch(re.escape(local) + r"\+(inv-\d+)@" + re.escape(domain), address)
        if m:
            hints += find(m.group(1))
    if not hints:
        for ref in mail["references"]:
            row = conn.execute("SELECT invoice_no FROM sent WHERE message_id=?", (ref,)).fetchone()
            if row:
                hints.append(row["invoice_no"])
    ours = bool(hints)      # it came back to an address or thread that we created
    # The subject can name more invoices than the one being replied to
    hints = list(dict.fromkeys(hints + find(mail["subject"])))

    sender, company = mail["sender"], mail["sender"].split("@")[-1]
    exact = {r["customer"] for r in known.values() if r["email"] == sender}
    # Several customers can share an inbox through + addresses, and Gmail replies without the + part
    same_inbox = {r["customer"] for r in known.values() if base_address(r["email"]) == base_address(sender)}
    # A colleague, if the domain belongs to this one customer and isn't a public provider
    same_company = {r["customer"] for r in known.values() if r["email"].split("@")[-1] == company}
    if company in PUBLIC_DOMAINS or len(same_company) > 1:
        same_company = set()
    senders = exact or same_inbox or same_company

    if senders and not hints:
        hints = find(mail["body"])      # a new email instead of a reply: see which invoice it names
        mine = [no for no in hints if known[no]["customer"] in senders]
        if hints and not mine:
            return None, hints, "the sender and the invoice belong to different customers"
        hints = mine
        if not hints and len(senders) == 1:
            open_ones = [r["invoice_no"] for r in known.values()
                         if r["customer"] in senders and r["status"] not in rules.CLOSED]
            hints = open_ones if len(open_ones) == 1 else []
    customers = {known[h]["customer"] for h in hints}
    if len(customers) > 1:
        return None, hints, "names invoices from different customers"
    if senders:
        if customers and not customers <= senders:
            return None, hints, "the sender and the invoice belong to different customers"
        if not customers and len(senders) > 1:
            return None, [], "comes from a customer inbox, but does not say which customer or invoice"
        if mail["forged"]:
            return None, hints, FORGED
        return (customers or senders).pop(), hints, ""
    if ours:
        # Reply addresses can be guessed, so a stranger is not trusted. No customer is returned,
        # so that a stranger can't put a customer's reminders on hold either.
        return None, hints, OTHER_SENDER
    if hints or find(mail["body"]):
        return None, hints or find(mail["body"]), UNKNOWN
    return None, [], "ignore"


# ---------- step 1: fetch ----------

def store_mail(conn, mail, spam=False):
    """Save one email. Saving comes first, so a crash later can't lose it."""
    now = clock.now(conn)
    received = clock.at(conn, mail["sent_at"] or time.time())
    message_id = mail["message_id"] or "no-id-" + hashlib.sha256(
        f"{mail['sender']}{mail['sent_at']}{mail['body']}".encode()).hexdigest()
    if mail["sender"] == config.AGENT_EMAIL:
        return
    if mail["bounce"]:
        raw = mail["raw_text"].lower()
        if mail["forged"] or ("action: delayed" in raw and "action: failed" not in raw):
            return      # not from a real mail server, or still being delivered
        rows = [conn.execute("SELECT invoice_no FROM sent WHERE message_id=?", (ref,)).fetchone()
                for ref in re.findall(r"<[^<>\s]+>", mail["raw_text"])]
        for no in {row["invoice_no"] for row in rows if row}:   # it quotes several emails of one invoice
            inv = db.invoice(conn, no)
            db.log(conn, now, "bounce", "Email bounced", inv["email"], inv)
            rules.delivery_failed(conn, now, inv, f"{inv['email']} bounced")
        return
    customer, hints, note = match(conn, mail)
    if spam and note in ("ignore", UNKNOWN):
        return      # real spam. Anything tied to a customer or a reply address is still shown to a person
    state = "ignored" if note == "ignore" else "check" if note else "new"
    if state == "new" and not mail["body"]:
        state, note = "check", "the email has no text"
    recent = conn.execute("SELECT count(*) FROM replies WHERE customer=? AND stored_at>?",
                          (customer, time.time() - 3600)).fetchone()[0]
    if state == "new" and recent >= config.MAX_REPLIES_PER_HOUR:
        state, note = "check", f"more than {config.MAX_REPLIES_PER_HOUR} emails from this customer within an hour"
    cur = conn.execute(
        "INSERT OR IGNORE INTO replies (message_id, sender, subject, body, attachments, received_at,"
        " customer, hints, auto, state, note, stored_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (message_id, mail["sender"], mail["subject"], mail["body"], mail["attachments"],
         received.isoformat(timespec="seconds"), customer, ", ".join(hints), int(mail["auto"]), state,
         "" if state == "ignored" else note, time.time()))
    if not cur.rowcount:
        return      # seen before
    if spam:
        db.log(conn, now, "email", "Found a customer reply in the spam folder", mail["sender"], customer=customer)
    if state == "ignored":
        db.log(conn, now, "email", f"Ignored an email from {mail['sender']}", "Not from a customer and names no invoice")
    elif state == "check":
        db.log(conn, now, "email", "A reply needs a person to sort it", note, customer=customer)


_box = None     # kept open between ticks: Gmail limits how often you may log in
_folders = {}


def fetch_replies(conn):
    global _box, _folders
    if _box is None:
        _box = mailbox.imap()
        # Gmail sometimes puts genuine customer replies in spam
        _folders = {"inbox": "INBOX", "spam": mailbox.special_folder(_box, "\\Junk")}
    mails, positions = [], {}
    try:
        for name, folder in _folders.items():
            if folder:
                folder_id, last_uid, messages = mailbox.fetch(
                    _box, folder, db.get(conn, f"{name}_id"), int(db.get(conn, f"{name}_uid", 0)))
                for _, raw in messages:
                    try:
                        mails.append((mailbox.parse(raw), name == "spam"))
                    except Exception as e:      # one broken email must not block the rest
                        with conn:
                            db.log(conn, clock.now(conn), "error", "Skipped an email that could not be opened",
                                   f"{type(e).__name__}: {e}"[:200])
                positions[f"{name}_id"] = folder_id
                positions[f"{name}_uid"] = max([last_uid] + [uid for uid, _ in messages])
    except Exception:
        _box = None     # reconnect on the next tick
        raise
    # In the order they were written, even when one landed in the inbox and one in spam
    mails.sort(key=lambda m: m[0]["sent_at"] or time.time())
    with db.LOCK, conn:     # all or nothing: after a crash they are simply fetched again
        for mail, spam in mails:
            store_mail(conn, mail, spam)
        for key, value in positions.items():
            db.put(conn, key, value)


# ---------- step 2: read and act ----------

def needs_person(conn, reply, why):
    conn.execute("UPDATE replies SET state='check', note=? WHERE id=?", (why, reply["id"]))
    db.log(conn, clock.now(conn), "email", "A reply needs a person to sort it", why, customer=reply["customer"])


def quote(reply):
    attached = f" (attached: {reply['attachments']})" if reply["attachments"] else ""
    return f"“{reply['body'].strip()[:2000]}”{attached}"


def process_replies(conn, read=reader.read):
    todo = conn.execute("SELECT * FROM replies WHERE state='new' ORDER BY received_at, id").fetchall()
    blocked = set()     # customers with an unread earlier reply: keep theirs in order
    for reply in todo:
        if reply["customer"] in blocked or reply["retry_after"] > time.time():
            blocked.add(reply["customer"])
            continue
        hints = [h for h in reply["hints"].split(", ") if h]
        invoices = conn.execute("SELECT * FROM invoices WHERE customer=? ORDER BY invoice_no",
                                (reply["customer"],)).fetchall()
        received = datetime.fromisoformat(reply["received_at"])
        promises = conn.execute("SELECT * FROM promises WHERE state='active'").fetchall()
        try:
            parsed = read(reply, invoices, promises, received)     # slow, so outside the lock
        except reader.Busy as e:
            with db.LOCK, conn:
                tries = reply["tries"] + 1
                conn.execute("UPDATE replies SET tries=?, retry_after=? WHERE id=?",
                             (tries, time.time() + config.BUSY_WAIT, reply["id"]))
                if tries == 1:
                    db.log(conn, clock.now(conn), "error", "Gemini is busy, the reply waits and emails to them are on hold",
                           str(e)[:120], customer=reply["customer"])
                if tries >= config.MAX_BUSY_TRIES:
                    needs_person(conn, reply, "the agent could not read it, Gemini stayed busy")
            return      # the next reply would hit the same limit
        except reader.ReadError as e:
            blocked.add(reply["customer"])
            with db.LOCK, conn:
                tries = reply["errors"] + 1
                conn.execute("UPDATE replies SET errors=?, retry_after=? WHERE id=?",
                             (tries, time.time() + 30 * tries, reply["id"]))
                db.log(conn, clock.now(conn), "error", f"Reading a reply failed (try {tries}), emails to them are on hold",
                       str(e), customer=reply["customer"])
                if tries >= config.MAX_READ_TRIES:
                    needs_person(conn, reply, "the agent could not read it")
            continue

        with db.LOCK, conn:
            now = clock.now(conn)
            # A person may have sorted this one while the LLM was working
            if conn.execute("SELECT state FROM replies WHERE id=?", (reply["id"],)).fetchone()["state"] != "new":
                continue
            fresh = conn.execute("SELECT * FROM invoices WHERE customer=? ORDER BY invoice_no",
                                 (reply["customer"],)).fetchall()
            try:
                items = rules.prepare(parsed, fresh, hints, reply["body"], received)
            except rules.NeedsPerson as e:
                if reply["auto"] and not hints:
                    conn.execute("UPDATE replies SET state='ignored' WHERE id=?", (reply["id"],))
                    db.log(conn, now, "email", "Ignored an automatic email", str(e), customer=reply["customer"])
                else:
                    needs_person(conn, reply, str(e))
                continue
            except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
                needs_person(conn, reply, "the agent's reading of it made no sense")
                continue
            for item in items:
                inv = db.invoice(conn, item["invoice_no"])
                db.log(conn, now, "reply", f"Read a reply as: {TYPES[item['type']]}", quote(reply), inv)
                rules.apply_reply(conn, now, item, reply["id"])
            if reply["auto"]:
                # An out-of-office is not an answer. But ticket systems also mark a person's reply
                # as automatic, which is why these are read like any other.
                conn.execute("UPDATE reply_invoices SET type='auto' WHERE reply_id=? AND type='other'", (reply["id"],))
            conn.execute("UPDATE replies SET state='done' WHERE id=?", (reply["id"],))


TYPES = {"promise": "promises to pay", "dispute": "disputes the invoice", "paid": "says it is paid",
         "other": "anything else"}


# ---------- step 3: send ----------

def send_due(conn, steps):
    due = rules.due_invoices(conn, clock.now(conn), steps)[:config.SEND_BATCH]
    if not due:
        return
    server = mailbox.smtp()
    try:
        for row in due:
            with db.LOCK, conn:
                inv = db.invoice(conn, row["invoice_no"])
                if inv["version"] != row["version"]:
                    continue    # a person acted on it a moment ago
                step = steps[inv["next_step"]]
                message_id = mailbox.new_message_id(inv["invoice_no"])
                earlier = [r["message_id"] for r in conn.execute(
                    "SELECT message_id FROM sent WHERE invoice_no=? AND state='sent' ORDER BY id", (inv["invoice_no"],))]
                # Written down before sending. If we crash now, recover() finds out if it went.
                conn.execute("INSERT INTO sent (invoice_no, round, step, message_id, state) VALUES (?,?,?,?,'sending')",
                             (inv["invoice_no"], inv["round"], inv["next_step"], message_id))
            fields = {"invoice_no": inv["invoice_no"], "contact_name": inv["contact_name"],
                      "amount_inr": rules.inr(inv["outstanding"]), "due_date": rules.nice_date(inv["due_date"])}
            msg = mailbox.build(inv["email"], step["subject"].format(**fields), step["body"].format(**fields),
                                inv["invoice_no"], message_id, earlier)
            try:
                server.send_message(msg)
            except smtplib.SMTPRecipientsRefused as e:
                with db.LOCK, conn:
                    conn.execute("DELETE FROM sent WHERE message_id=?", (message_id,))
                if all(code < 500 for code, _ in e.recipients.values()):
                    raise       # a temporary refusal: try again later
                with db.LOCK, conn:
                    rules.delivery_failed(conn, clock.now(conn), db.invoice(conn, inv["invoice_no"]), str(e)[:200])
                continue
            except smtplib.SMTPResponseException as e:   # server said no, so it was not sent
                with db.LOCK, conn:
                    conn.execute("DELETE FROM sent WHERE message_id=?", (message_id,))
                why = e.smtp_error.decode(errors="replace") if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
                # Only a permanent no to this one email. 5.4.5 is Gmail's daily limit, which stops all of them.
                if not isinstance(e, smtplib.SMTPDataError) or e.smtp_code < 500 or "5.4.5" in why:
                    raise
                with db.LOCK, conn:
                    rules.delivery_failed(conn, clock.now(conn), db.invoice(conn, inv["invoice_no"]), why[:200])
                continue
            with db.LOCK, conn:
                mark_sent(conn, message_id, steps)
    finally:
        try:
            server.quit()
        except smtplib.SMTPException:
            pass


def mark_sent(conn, message_id, steps):
    now = clock.now(conn).isoformat(timespec="seconds")
    row = conn.execute("SELECT * FROM sent WHERE message_id=?", (message_id,)).fetchone()
    conn.execute("UPDATE sent SET state='sent', sent_at=? WHERE id=?", (now, row["id"]))
    inv = db.invoice(conn, row["invoice_no"])
    if inv["round"] == row["round"]:
        db.update_invoice(conn, inv["invoice_no"], next_step=row["step"] + 1, last_sent_at=now)
    step = steps[row["step"]]
    db.log(conn, clock.now(conn), "sent", f"Sent {step['name']} to {inv['email']}",
           f"Playbook step {row['step'] + 1} of {len(steps)}, day {step['day']}", inv)


def recover(conn, steps):
    """Emails that were being sent when the app or the connection died."""
    for row in conn.execute("SELECT * FROM sent WHERE state='sending'").fetchall():
        found = mailbox.was_sent(row["message_id"])
        with db.LOCK, conn:
            if found is False:
                conn.execute("DELETE FROM sent WHERE id=?", (row["id"],))   # will be sent again
            else:
                # Found, or impossible to know. Skipping one reminder beats sending it twice.
                mark_sent(conn, row["message_id"], steps)


# ---------- the loop ----------

def start_over(conn):
    """The page only asks for this. The loop does it between ticks, so nothing from the old
    run is still being read or sent. Mail already in the inbox is not read again."""
    with db.LOCK, conn:
        for table in ("settings", "invoices", "promises", "sent", "replies", "reply_invoices", "activity"):
            conn.execute(f"DELETE FROM {table}")
        db.load_invoices(conn)
        clock.start(conn)


def tick(conn, steps, read=reader.read):
    if db.get(conn, "start_over"):
        start_over(conn)
    fetch_replies(conn)
    process_replies(conn, read)
    with db.LOCK, conn:
        clock.remember(conn)
    if clock.paused(conn):
        return
    recover(conn, steps)
    with db.LOCK, conn:
        now = clock.now(conn)
        rules.check_promises(conn, now)
        rules.check_silence(conn, now, steps)
    send_due(conn, steps)


def run_forever():
    conn = db.connect()
    steps = load_playbook()
    last_error, failures = None, 0
    while True:
        try:
            tick(conn, steps)
            error = None
        except Exception as e:      # the agent must outlive a dropped connection
            traceback.print_exc()
            error = f"{type(e).__name__}: {e}"
        if error and error != last_error:       # say it once, not every 3 seconds
            with db.LOCK, conn:
                db.log(conn, clock.now(conn), "error", "The agent hit a problem and will keep retrying", error)
        with conn:
            db.put(conn, "last_error", error or "")
        last_error = error
        failures = failures + 1 if error else 0
        time.sleep(min(60, config.TICK_SECONDS * 2 ** min(failures, 5)))

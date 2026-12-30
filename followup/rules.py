"""Every decision the agent makes about an invoice. No email and no LLM in here.

The LLM turns a reply into data. This file checks that data and decides what happens.
"""
import re
from datetime import date, datetime, timedelta
from itertools import combinations

from . import config, db

CLOSED = ("paid", "closed")
OWN_FLAGS = ("Disputed after", "Has given")      # flags written by these rules, not taken from the reply
# Statuses a person has to act on, with the actions the workspace offers for each
ATTENTION = {
    "confirming": ("received", "not_received"),
    "disputed": ("resolve", "close"),
    "promise_passed": ("resume", "close"),
    "no_reply": ("resume", "close"),
}


class NeedsPerson(Exception):
    """The reply can't be applied safely, so a person has to look at it."""


def inr(n):
    """1234567 -> 12,34,567"""
    s = str(int(n))
    head, tail = s[:-3], s[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return ",".join(groups + [tail])


def nice_date(iso):
    d = date.fromisoformat(iso[:10])
    return f"{d.day} {d:%b %Y}"


# ---------- checking what the LLM returned ----------

def split_lump_sum(amount, invoices):
    """Invoices that one payment covers exactly, or None if that isn't clear."""
    matches = [combo for n in range(1, len(invoices) + 1) for combo in combinations(invoices, n)
               if sum(i["outstanding"] for i in combo) == amount]
    return {i["invoice_no"] for i in matches[0]} if len(matches) == 1 else None


def numeric_dates(text, received):
    """Coming dates written like 12/1 or 3-1-27, day first. Not 2-3, which is usually a range."""
    today, out = received.date(), set()
    for d, sep, m, y in re.findall(r"(?<![\d/.-])(\d{1,2})([/-])(\d{1,2})(?:[/-](\d{4}|\d{2}))?(?![\d/-])", text):
        if sep == "-" and not y:
            continue
        years = [int(y) % 100 + 2000] if y else [today.year, today.year + 1]
        for year in years:
            try:
                day = date(year, int(m), int(d))
            except ValueError:
                continue
            if today <= day <= today + timedelta(days=200):
                out.add(day.isoformat())
    return out


def clean_promises(raw, inv, paid_amount, received):
    """Checked list of (date, amount). An instalment without an amount takes what is left."""
    left = max(0, inv["outstanding"] - (paid_amount or 0))
    out = []
    for i, p in enumerate(raw):
        if not p.get("date"):
            continue
        try:
            day = date.fromisoformat(p["date"])
        except (ValueError, TypeError):
            raise NeedsPerson(f"the promise date '{p['date']}' is not a real date")
        if day > received.date() + timedelta(days=config.MAX_PROMISE_DAYS):
            raise NeedsPerson(f"they promise to pay only on {nice_date(day.isoformat())}, "
                              f"more than {config.MAX_PROMISE_DAYS} days away")
        if left <= 0:
            raise NeedsPerson(f"they say {inv['invoice_no']} is paid in full, but also promise to pay more")
        amount = p.get("amount")
        if amount is None:
            if i < len(raw) - 1:
                raise NeedsPerson("an instalment has no amount")
            amount = left
        amount = round(amount)
        if amount <= 0 or amount > left:
            raise NeedsPerson(f"promised Rs {inr(max(amount, 0))} on {inv['invoice_no']}, but Rs {inr(left)} is owed")
        left -= amount
        out.append((day.isoformat(), amount))
    return sorted(out)


def prepare(parsed, invoices, hints, body, received):
    """Turn LLM output into one checked item per invoice, or raise NeedsPerson."""
    if parsed.get("suspicious"):
        raise NeedsPerson("it looks like an attempt to instruct or trick the agent. Nothing was changed")
    by_no = {i["invoice_no"]: i for i in invoices}
    items = parsed["items"]
    if not items:
        raise NeedsPerson("could not tell which invoice this is about")
    named = [i["invoice_no"] for i in items]
    for no in named:
        if no not in by_no:
            raise NeedsPerson(f"{no} does not belong to this customer")
    if len(set(named)) != len(named):
        raise NeedsPerson("the same invoice was read twice")
    # Without a reply address or thread to go by, don't trust a guess
    if not hints and len(invoices) > 1 and set(named) != set(by_no):
        for no in named:
            if no.split("-")[-1] not in body:
                raise NeedsPerson("the customer has several invoices and did not say which one")

    lump = parsed.get("lump_sum_paid")
    covered = None
    amounts = {i.get("paid_amount") for i in items if i["type"] == "paid"}
    if not lump and len(items) > 1 and len(amounts) == 1 and None not in amounts:
        # The same amount on every invoice: one payment, unless it fits each of them
        same = amounts.pop()
        if any(same > by_no[n]["outstanding"] for n in named):
            lump = same
    total = lump or items[0].get("paid_amount") or 0
    if len(items) == 1 and items[0]["type"] == "paid" and total > by_no[named[0]]["outstanding"]:
        # Written under one invoice, but too much for it. "The remaining" is then their other invoices
        open_ones = [i for i in invoices if i["status"] not in CLOSED]
        fits = split_lump_sum(total, open_ones) or ()
        if named[0] in fits:
            named = [i["invoice_no"] for i in open_ones] if items[0].get("promises") else sorted(fits)
            items, lump = [dict(items[0], invoice_no=no) for no in named], total
        elif items[0].get("promises"):
            raise NeedsPerson(f"Rs {inr(total)} was paid, more than is owed on {named[0]}, and more is promised")
    if lump and len(items) > 1:
        covered = split_lump_sum(lump, [by_no[n] for n in named])
        if covered is None:
            raise NeedsPerson(f"Rs {inr(lump)} was paid across {', '.join(named)}, but the split is not clear")

    out = []
    for item in items:
        inv = by_no[item["invoice_no"]]
        kind, paid = item["type"], item.get("paid_amount")
        promises = item.get("promises") or []
        reason = (item.get("reason") or "").strip()
        if kind not in ("promise", "dispute", "paid", "other"):
            raise NeedsPerson(f"unknown reply type '{kind}'")
        if paid is not None and paid <= 0:
            paid = None
        if inv["status"] in CLOSED and kind == "promise":
            kind, promises = "other", []
        if kind == "promise" and paid:
            kind = "paid"       # part paid, part promised: someone has to check the money first
        if covered is not None and kind != "dispute":
            if inv["invoice_no"] in covered:
                kind, paid, promises = "paid", inv["outstanding"], []
                reason = f"Rs {inr(lump)} paid is exactly {' + '.join(sorted(covered))}"
            else:
                kind, paid = "promise" if promises else "other", None
        dates = clean_promises(promises, inv, paid if kind == "paid" else 0, received) \
            if kind in ("promise", "paid") else []
        if kind == "paid" and covered is None and paid and paid != inv["outstanding"]:
            fits = split_lump_sum(paid, [i for i in invoices if i["status"] not in CLOSED])
            if fits and inv["invoice_no"] not in fits:
                reason = f"{reason} Note: this amount is exactly {' + '.join(sorted(fits))}.".strip()
        written = numeric_dates(body, received)
        if kind == "promise" and written and not written & {d for d, _ in dates}:
            raise NeedsPerson(f"the reply says {' and '.join(map(nice_date, sorted(written)))}, "
                              "but it was read as a different date")
        if kind == "promise" and not dates:
            kind = "other"
            reason = (reason + " (no date to hold them to)").strip()
        out.append({"invoice_no": inv["invoice_no"], "type": kind, "promises": dates,
                    "paid_amount": round(paid) if paid else None, "reason": reason,
                    # Disputes and payments go to a person anyway, so a flag would only repeat that
                    "flag": (item.get("flag") or "").strip() or None if kind in ("promise", "other") else None})
    return out


# ---------- acting on a reply ----------

def describe_promises(promises):
    return " and ".join(f"Rs {inr(a)} by {nice_date(d)}" for d, a in promises)


def _set_promises(conn, no, promises):
    conn.execute("UPDATE promises SET state='replaced' WHERE invoice_no=? AND state='active'", (no,))
    conn.executemany("INSERT INTO promises (invoice_no, date, amount) VALUES (?,?,?)",
                     [(no, d, a) for d, a in promises])


def add_flag(conn, inv, text):
    old = inv["flag"]
    if not old or text not in old:
        db.update_invoice(conn, inv["invoice_no"], flag=f"{old}; {text}"[:400] if old else text)


def active_promises(conn, no):
    return conn.execute("SELECT * FROM promises WHERE invoice_no=? AND state='active' ORDER BY date, id",
                        (no,)).fetchall()


def _move(conn, now, inv, status, reason, **fields):
    db.update_invoice(conn, inv["invoice_no"], status=status, reason=reason, **fields)
    if status != inv["status"]:
        db.log(conn, now, "status", f"{LABELS[inv['status']]} → {LABELS[status]}", reason, inv)


def apply_reply(conn, now, item, reply_id=None):
    """Apply one checked item to its invoice, following the table in the README."""
    inv = db.invoice(conn, item["invoice_no"])
    no, status, kind = inv["invoice_no"], inv["status"], item["type"]
    reason, promises = item["reason"], item["promises"]
    if reply_id:
        conn.execute("INSERT INTO reply_invoices VALUES (?,?,?,?,?)",
                     (reply_id, no, inv["round"], kind, reason))
    if item["flag"]:
        add_flag(conn, inv, item["flag"])
        db.log(conn, now, "flag", f"Flagged for a person: {item['flag']}", reason, inv)

    if status in CLOSED:
        if kind == "dispute":
            add_flag(conn, db.invoice(conn, no), f"Disputed after it was {status}: {reason}")
        db.log(conn, now, "reply", f"Logged, invoice is already {status}", reason, inv)

    elif kind == "dispute":
        _set_promises(conn, no, [])
        _move(conn, now, inv, "disputed", reason or "Customer disputes the invoice",
              dispute=reason or "No reason given")

    elif kind == "paid":
        _set_promises(conn, no, promises)
        text = f"Says Rs {inr(item['paid_amount'])} was paid" if item["paid_amount"] else "Says it was paid"
        if promises:
            text += f", and promises {describe_promises(promises)}"
        if reason:
            text += f". {reason}"
        _move(conn, now, inv, "confirming", text, claimed=item["paid_amount"])

    elif kind == "promise":
        if status in ("disputed", "confirming"):
            db.log(conn, now, "reply", f"Promise logged: {describe_promises(promises)}",
                   f"Status stays '{LABELS[status].lower()}' because a person is handling it", inv)
            return
        _set_promises(conn, no, promises)
        text = f"Promised {describe_promises(promises)}"
        short = inv["outstanding"] - sum(a for _, a in promises)
        if short > 0:
            text += f". Rs {inr(short)} has no date"
        if status == "promised":
            db.log(conn, now, "status", "Promise updated", text, inv)
        _move(conn, now, inv, "promised", text)
        times = conn.execute("SELECT count(*) FROM reply_invoices WHERE invoice_no=? AND round=? AND type='promise'",
                             (no, inv["round"])).fetchone()[0]
        if times >= 3:      # otherwise a new date each week would keep people out of it forever
            flag = f"Has given {times} payment dates so far without paying"
            add_flag(conn, db.invoice(conn, no), flag)
            db.log(conn, now, "flag", f"Flagged for a person: {flag}", text, inv)

    else:
        if status == "no_reply":    # it no longer says "no reply" once they have written
            db.update_invoice(conn, no, reason=f"They replied after the last email: {reason or 'see the history'}")
        after = "chasing continues" if status == "chasing" else f"status stays '{LABELS[status].lower()}'"
        db.log(conn, now, "reply", f"Logged, {after}", reason or "Nothing to act on", inv)


# ---------- time passing ----------

def check_promises(conn, now):
    today = now.date().isoformat()   # a promise for the 30th is broken once the 31st starts
    for inv in conn.execute("SELECT * FROM invoices WHERE status='promised'").fetchall():
        late = [p for p in active_promises(conn, inv["invoice_no"]) if p["date"] < today]
        if late:
            p = late[0]
            conn.execute("UPDATE promises SET state='missed' WHERE id=?", (p["id"],))
            _move(conn, now, inv, "promise_passed",
                  f"Promised Rs {inr(p['amount'])} by {nice_date(p['date'])}, no payment recorded",
                  broken_promises=inv["broken_promises"] + 1)


def waiting_reply(conn, customer):
    """An unread reply from this customer may change everything, so hold their emails."""
    return conn.execute("SELECT 1 FROM replies WHERE customer=? AND state IN ('new','check')",
                        (customer,)).fetchone() is not None


def due_at(inv, steps):
    """When the next playbook step is due, or None when all steps are sent.

    Counted from the previous email actually sent, so steps never bunch up after a delay.
    """
    k = inv["next_step"]
    if k >= len(steps):
        return None
    if k == 0 or not inv["last_sent_at"]:
        return datetime.min
    return datetime.fromisoformat(inv["last_sent_at"]) + timedelta(days=steps[k]["day"] - steps[k - 1]["day"])


def silent_at(inv, steps):
    """When an invoice with a finished playbook goes to a person."""
    if inv["next_step"] < len(steps) or not inv["last_sent_at"]:
        return None
    return datetime.fromisoformat(inv["last_sent_at"]) + timedelta(days=config.GRACE_DAYS)


def due_invoices(conn, now, steps):
    return [i for i in conn.execute("SELECT * FROM invoices WHERE status='chasing' ORDER BY invoice_no")
            if (due := due_at(i, steps)) is not None and due <= now and not waiting_reply(conn, i["customer"])]


def check_silence(conn, now, steps):
    for inv in conn.execute("SELECT * FROM invoices WHERE status='chasing'").fetchall():
        when = silent_at(inv, steps)
        if when is None or when > now or waiting_reply(conn, inv["customer"]):
            continue
        answered = conn.execute("SELECT summary FROM reply_invoices WHERE invoice_no=? AND round=? AND type!='auto'"
                                " ORDER BY reply_id DESC",
                                (inv["invoice_no"], inv["round"])).fetchone()
        if answered:
            outcome = f"They replied, but gave no clear answer: {answered['summary'] or 'see the history'}"
        elif inv["round"] > 1:
            outcome = "No reply since chasing restarted"
        else:
            outcome = "No reply from the customer"
        _move(conn, now, inv, "no_reply", f"All {len(steps)} emails sent. {outcome}")


def catching_up(conn, now, steps):
    """True while something that is already due hasn't been done yet."""
    if due_invoices(conn, now, steps) or conn.execute("SELECT 1 FROM replies WHERE state='new'").fetchone():
        return True
    if any((when := silent_at(i, steps)) and when <= now and not waiting_reply(conn, i["customer"])
           for i in conn.execute("SELECT * FROM invoices WHERE status='chasing'")):
        return True
    return conn.execute("SELECT 1 FROM promises p JOIN invoices i USING (invoice_no) WHERE p.state='active'"
                        " AND i.status='promised' AND p.date<?", (now.date().isoformat(),)).fetchone() is not None


def next_event(conn, now, steps):
    """The next moment something will happen, for the 'jump' button."""
    times = []
    for inv in conn.execute("SELECT * FROM invoices WHERE status='chasing'"):
        times.append(due_at(inv, steps) or silent_at(inv, steps))
    for p in conn.execute("SELECT p.date FROM promises p JOIN invoices i USING (invoice_no)"
                          " WHERE p.state='active' AND i.status='promised'"):
        times.append(datetime.fromisoformat(p["date"]) + timedelta(days=1))
    return min((t for t in times if t and t > now), default=None)


def delivery_failed(conn, now, inv, why):
    if inv["status"] == "chasing":
        _move(conn, now, inv, "no_reply", f"Email could not be delivered: {why}")


# ---------- what a person can do ----------

def restart_chasing(conn, now, inv, reason):
    """Start again at step 1. Step 2 says 'we have not received a response', which
    would be untrue for a customer who disputed or promised."""
    _set_promises(conn, inv["invoice_no"], [])
    _move(conn, now, inv, "chasing", reason, round=inv["round"] + 1, next_step=0,
          last_sent_at=None, claimed=None, dispute=None)


def record_payment(conn, now, inv, amount, settles, note):
    no = inv["invoice_no"]
    if not settles and not 0 < amount <= inv["outstanding"]:
        raise ValueError(f"Enter an amount between 1 and {inr(inv['outstanding'])}")
    left = inv["outstanding"] - amount
    if settles or left == 0:
        why = f"Rs {inr(amount)} received"
        if left > 0:
            why += f", accepted as full settlement (Rs {inr(left)} short)"
        conn.execute("UPDATE promises SET state='kept' WHERE invoice_no=? AND state='active'", (no,))
        _move(conn, now, inv, "paid", f"{why}. {note}".strip(), outstanding=0, claimed=None, dispute=None)
        return

    why = f"Rs {inr(amount)} received, Rs {inr(left)} still owed"
    db.log(conn, now, "person", "Part payment recorded", why, inv)
    # A payment meets the earliest promises first. But money the customer had already claimed was
    # paid before those promises, so then only what the promises no longer cover counts.
    promises = active_promises(conn, no)
    extra = amount if inv["status"] != "confirming" else sum(p["amount"] for p in promises) - left
    for p in promises:
        if extra <= 0:
            break
        used = min(extra, p["amount"])
        extra -= used
        if used == p["amount"]:
            conn.execute("UPDATE promises SET state='kept' WHERE id=?", (p["id"],))
        else:
            conn.execute("UPDATE promises SET amount=amount-? WHERE id=?", (used, p["id"]))
    db.update_invoice(conn, no, outstanding=left, claimed=None)
    inv = db.invoice(conn, no)
    rest = [(p["date"], p["amount"]) for p in active_promises(conn, no)]
    if inv["dispute"]:
        _move(conn, now, inv, "disputed", inv["dispute"])
    elif rest:
        _move(conn, now, inv, "promised", f"{why}. Promised {describe_promises(rest)}")
    elif inv["status"] != "chasing":
        restart_chasing(conn, now, inv, why)


def person_action(conn, now, no, action, version, note="", amount=None, settles=False):
    """Returns an error message, or None when done."""
    inv = db.invoice(conn, no)
    if inv is None:
        return "No such invoice"
    if inv["version"] != version:
        return f"{no} changed while you were looking at it. Check it again, nothing was done."
    allowed = ATTENTION.get(inv["status"], ())
    if action == "received" and inv["status"] not in CLOSED:
        pass    # a payment can arrive at any time
    elif action == "clear_flag" and inv["flag"]:
        pass
    elif action not in allowed:
        return f"Can't do that while {no} is {LABELS[inv['status']].lower()}"
    if action == "close" and inv["status"] != "disputed" and not note:
        return "Add a note to close this invoice"

    done = {"received": "Payment received", "not_received": "Payment not received",
            "resolve": "Dispute resolved", "resume": "Resume chasing", "close": "Closed",
            "clear_flag": "Flag cleared"}[action]
    if action == "received":
        amount = inv["outstanding"] if amount is None else amount
        if amount <= 0:
            return "Enter the amount received"
        if not settles and amount > inv["outstanding"]:
            return f"Only Rs {inr(inv['outstanding'])} is owed on {no}"
    db.log(conn, now, "person", done, note, inv)
    why = f"{done}. {note}".strip() if note else done
    if action == "received":
        record_payment(conn, now, inv, amount, settles, note)
    elif action == "not_received" and inv["dispute"]:
        _move(conn, now, inv, "disputed", f"{done}, and the earlier dispute is still open: {inv['dispute']}",
              claimed=None)
    elif action in ("not_received", "resolve", "resume"):
        restart_chasing(conn, now, inv, why)
    elif action == "close":
        _set_promises(conn, no, [])
        _move(conn, now, inv, "closed", why, dispute=None, claimed=None)
    elif action == "clear_flag":
        db.update_invoice(conn, no, flag=None)


LABELS = {
    "chasing": "Chasing", "promised": "Promised", "promise_passed": "Promise date passed",
    "disputed": "Disputed", "confirming": "Waiting for confirmation", "no_reply": "No clear reply",
    "paid": "Paid", "closed": "Closed",
}

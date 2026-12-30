"""The workspace: what needs a person, every invoice, and everything the agent did."""
from datetime import date, datetime

from flask import Flask, abort, redirect, render_template, request, url_for

from . import agent, clock, db, rules

app = Flask(__name__)
TODO = {"confirming": "Has the money arrived?", "disputed": "Settle it with the customer, then resume or close",
        "promise_passed": "The money hasn't come", "no_reply": "Reminders are finished, maybe call them"}


def events(rows):
    """The activity log as a person would tell it, newest first. One reply is one event: what the
    customer wrote, how it was read and what changed, instead of a line for each."""
    out = []
    for a in rows:
        kind, text, reason = a["kind"], a["text"], a["reason"]
        words = text.startswith(("Read a reply as: ", "Sorted a reply as: "))
        last = out[-1] if out else None
        if (last and last["who"] != "Agent" and not words and kind in ("status", "flag", "reply")
                and a["invoice_no"] and (last["invoice_no"], last["at"]) == (a["invoice_no"], a["at"])):
            repeats = kind == "flag" or not reason or reason.startswith(last["text"])
            last["why"].append(text if repeats else f"{text}. {reason}")
            continue
        who, why = "You" if kind == "person" else "Agent", [reason] if reason else []
        if words:
            who, why = "Customer", [text.replace("Read a reply as", "Read as").replace("Sorted a reply", "You sorted it")]
            text = reason
        elif kind == "sent":
            text, address = text.split(" to ")
            why = [f"{reason}, to {address}"]
        out.append({"at": a["at"], "day": a["at"][:10], "who": who, "kind": kind, "text": text, "why": why,
                    "invoice_no": a["invoice_no"], "customer": a["customer"]})
    return out[::-1]


def history(conn, invoice_no):
    """One invoice's events, plus the last contact in each direction."""
    told = events(conn.execute("SELECT * FROM activity WHERE invoice_no=? ORDER BY id", (invoice_no,)))
    replies = [e for e in told if e["who"] == "Customer"]
    return {"events": told, "sent": [e["at"] for e in told if e["kind"] == "sent"],
            "replied": replies[0]["at"] if replies else None,
            "flag_is_new": bool(replies) and any(w.startswith("Flagged") for w in replies[0]["why"])}


app.jinja_env.globals.update(inr=rules.inr, LABELS=rules.LABELS, TODO=TODO, OWN_FLAGS=rules.OWN_FLAGS)
app.jinja_env.filters["day"] = rules.nice_date
app.jinja_env.filters["days_before"] = lambda day, now: (now.date() - date.fromisoformat(day)).days
app.jinja_env.filters["weekday"] = lambda s: f"{date.fromisoformat(s):%A %d %b %Y}"
app.jinja_env.filters["moment"] = lambda s: f"{datetime.fromisoformat(s):%d %b, %H:%M}"
STEPS = agent.load_playbook()
TABS = ("attention", "invoices", "activity")


@app.before_request
def same_site_only():
    # The workspace has no login, so it only answers to its own address on this machine
    if request.host.split(":")[0] not in ("127.0.0.1", "localhost"):
        abort(403)
    # Stops another website open in the same browser from pressing buttons here
    origin = request.headers.get("Origin")
    if request.method == "POST" and origin and origin != request.host_url.rstrip("/"):
        abort(403)


@app.get("/")
def home():
    tab = request.args.get("tab", "attention")
    if tab not in TABS:
        abort(404)
    conn = db.connect()
    try:
        now = clock.now(conn)
        invoices = conn.execute("SELECT * FROM invoices ORDER BY invoice_no").fetchall()
        waiting = [i for i in invoices if i["status"] in rules.ATTENTION]
        finished = [i for i in invoices if i["status"] in rules.CLOSED]
        order = ["chasing", "promised", *rules.ATTENTION]       # who is being chased comes first
        open_ones = sorted((i for i in invoices if i not in finished), key=lambda i: order.index(i["status"]))
        flagged = [i for i in invoices if i["flag"] and i not in waiting]
        checks = conn.execute("SELECT * FROM replies WHERE state='check' ORDER BY id").fetchall()
        activity = events(conn.execute("SELECT * FROM (SELECT * FROM activity ORDER BY id DESC LIMIT 5000) ORDER BY id")) \
            if tab == "activity" else []
        upcoming = rules.next_event(conn, now, STEPS)
        return render_template(
            "index.html", tab=tab, now=now, invoices=invoices, waiting=waiting, open_ones=open_ones, finished=finished,
            history={i["invoice_no"]: history(conn, i["invoice_no"]) for i in waiting + flagged},
            flagged=flagged, checks=checks, activity=activity, steps=STEPS, upcoming=upcoming,
            paused=clock.paused(conn), started=db.get(conn, "started") == "1",
            day_seconds=float(db.get(conn, "day_seconds")),
            last_error=db.get(conn, "last_error"), message=request.args.get("message"),
            due={i["invoice_no"]: rules.due_at(i, STEPS) for i in invoices})
    finally:
        conn.close()


def back(message=None):
    tab = request.form.get("tab")
    return redirect(url_for("home", tab=tab if tab in TABS else "attention", message=message))


def rupees(text):
    """'2,00,000' -> 200000. Empty -> None."""
    text = (text or "").replace(",", "").strip()
    return round(float(text)) if text else None


@app.post("/invoice/<no>")
def act(no):
    conn = db.connect()
    try:
        amount = rupees(request.form.get("amount"))
        version = int(request.form["version"])
        with db.LOCK, conn:
            error = rules.person_action(
                conn, clock.now(conn), no, request.form["action"], version,
                note=request.form.get("note", "").strip(), amount=amount, settles="settles" in request.form)
        return back(error)
    except (ValueError, OverflowError):
        return back("That amount is not a number")
    finally:
        conn.close()


@app.post("/reply/<int:reply_id>")
def sort_reply(reply_id):
    """A person says what a reply means. It then follows the same rules as any other reply."""
    conn = db.connect()
    try:
        with db.LOCK, conn:
            now = clock.now(conn)
            reply = conn.execute("SELECT * FROM replies WHERE id=? AND state='check'", (reply_id,)).fetchone()
            if reply is None:
                return back("That reply was already sorted")
            if "dismiss" in request.form:
                conn.execute("UPDATE replies SET state='ignored' WHERE id=?", (reply_id,))
                db.log(conn, now, "person", "Reply dismissed", reply["body"][:300], customer=reply["customer"])
                return back()
            chosen = request.form.getlist("invoice")
            if not chosen:
                return back("Choose at least one invoice")
            kind, day = request.form["type"], request.form.get("date")
            if not kind:
                return back("Choose what the reply means")
            if kind == "promise" and not day:
                return back("A promise needs a date")
            amount, items = rupees(request.form.get("amount")), []
            if amount is not None and len(chosen) > 1:
                return back("Enter an amount only when choosing one invoice")
            for no in chosen:
                inv = db.invoice(conn, no)
                if inv is None or kind not in agent.TYPES:
                    abort(400)
                raw = [{"date": day, "amount": amount}] if kind == "promise" else []
                items.append({"invoice_no": no, "type": kind, "flag": None,
                              "promises": rules.clean_promises(raw, inv, 0, now),
                              "paid_amount": amount if kind == "paid" else None,
                              "reason": request.form.get("reason", "").strip()})
            for item in items:
                db.log(conn, now, "person", f"Sorted a reply as: {agent.TYPES[kind]}", agent.quote(reply),
                       db.invoice(conn, item["invoice_no"]))
                rules.apply_reply(conn, now, item, reply_id)
            conn.execute("UPDATE replies SET state='done' WHERE id=?", (reply_id,))
        return back()
    except rules.NeedsPerson as e:
        return back(f"Not saved: {e}")
    except (ValueError, OverflowError):
        return back("That amount is not a number")
    finally:
        conn.close()


@app.post("/clock")
def set_clock():
    conn = db.connect()
    try:
        with db.LOCK, conn:
            action = request.form["action"]
            if action == "toggle":
                clock.set_paused(conn, not clock.paused(conn))
                db.put(conn, "started", 1)
            elif action == "jump":
                # Jumping past work that is still due would make it happen days late
                if rules.catching_up(conn, clock.now(conn), STEPS):
                    return back("Emails are due now. Press Start or Resume first" if clock.paused(conn) else
                                "The agent is still working on what is due now. Try again in a few seconds")
                to = rules.next_event(conn, clock.now(conn), STEPS)
                if to:
                    clock.jump(conn, to)
                    db.log(conn, to, "person", f"Clock moved to {to:%d %b, %H:%M}", "Jumped to the next event")
            elif action == "speed":
                seconds = float(request.form["day_seconds"])
                if not 1 <= seconds <= clock.REAL_TIME:
                    return back("A day must last between 1 second and 24 hours")
                clock.set_speed(conn, seconds)
            elif action == "start_over":
                if clock.real_time(conn):
                    return back("Starting over is only for test runs, not when the clock runs in real time")
                db.put(conn, "start_over", 1)
                return back("Starting over. This takes a few seconds")
        return back()
    except ValueError:
        return back("That speed is not a number")
    finally:
        conn.close()

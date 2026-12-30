import time
from datetime import datetime, timedelta
from email.message import EmailMessage

import pytest

from followup import agent, clock, db, mailbox, rules
from scripts import samples
from tests.expected import EXPECTED, as_llm_output

NOW = datetime(2026, 12, 22, 11)
STEPS = agent.load_playbook()


def item(no, kind, promises=(), paid=None, flag=None, reason="r"):
    return {"invoice_no": no, "type": kind, "promises": list(promises), "paid_amount": paid,
            "flag": flag, "reason": reason}


def inv(conn, no):
    return db.invoice(conn, no)


def act(conn, no, action, now=NOW, **kw):
    return rules.person_action(conn, now, no, action, inv(conn, no)["version"], **kw)


def prepare(conn, customer, parsed, hints, body=""):
    rows = conn.execute("SELECT * FROM invoices WHERE customer=?", (customer,)).fetchall()
    return rules.prepare(parsed, rows, hints, body, NOW)


def mark_step(conn, no, step, when):
    db.update_invoice(conn, no, next_step=step, last_sent_at=when.isoformat())


# ---------- the 41 samples ----------

def test_samples_end_in_the_expected_status(conn):
    for n, customer, nos, body in samples.load():
        items = prepare(conn, customer, as_llm_output(n), nos, body)
        assert {i["invoice_no"]: (i["type"], i["promises"], bool(i["flag"])) for i in items} == EXPECTED[n], n
        for i in items:
            rules.apply_reply(conn, NOW, i)
    assert len(samples.load()) == 41
    status = {r["invoice_no"]: r["status"] for r in conn.execute("SELECT * FROM invoices")}
    assert status["INV-103"] == "confirming"        # disputed first, then said paid
    assert inv(conn, "INV-103")["dispute"]
    assert (status["INV-132"], status["INV-133"], status["INV-134"]) == ("promised", "confirming", "confirming")
    assert status["INV-142"] == "chasing"           # unsubscribe: flagged, chasing continues
    assert inv(conn, "INV-142")["flag"]


# ---------- checking LLM output ----------

@pytest.mark.parametrize("parsed", [
    {"items": []},
    {"items": [item("INV-999", "paid")]},
    {"items": [item("INV-103", "paid")]},                                      # another customer's
    {"items": [item("INV-101", "paid"), item("INV-101", "other")]},
    {"items": [item("INV-101", "promise", [{"date": "2026-02-30", "amount": None}])]},
    {"items": [item("INV-101", "promise", [{"date": "2036-01-01", "amount": None}])]},
    {"items": [item("INV-101", "promise", [{"date": "2026-12-30", "amount": 9999999}])]},
    {"items": [item("INV-101", "banana")]},
    {"items": [item("INV-101", "paid"), item("INV-102", "paid")], "lump_sum_paid": 5},
])
def test_bad_output_goes_to_a_person(conn, parsed):
    with pytest.raises(rules.NeedsPerson):
        prepare(conn, "Sharma Traders", parsed, ["INV-101"])


def test_unnamed_invoice_is_not_guessed(conn):
    with pytest.raises(rules.NeedsPerson):
        prepare(conn, "Sharma Traders", {"items": [item("INV-101", "paid")]}, [], "Paid.")
    assert prepare(conn, "Sharma Traders", {"items": [item("INV-101", "paid")]}, [], "Paid INV 101.")


def test_promise_without_date_is_other(conn):
    assert prepare(conn, "Sharma Traders", {"items": [item("INV-101", "promise")]}, ["INV-101"])[0]["type"] == "other"


def test_ambiguous_lump_sum():
    rows = [{"invoice_no": n, "outstanding": a} for n, a in (("A", 100), ("B", 100), ("C", 200))]
    assert rules.split_lump_sum(200, rows) is None      # C, or A + B
    assert rules.split_lump_sum(300, rows) is None
    assert rules.split_lump_sum(400, rows) == {"A", "B", "C"}


def test_indian_commas():
    assert [rules.inr(n) for n in (0, 999, 1000, 167610, 9888360)] == ["0", "999", "1,000", "1,67,610", "98,88,360"]


# ---------- statuses ----------

def test_vague_reply_does_not_undo_a_promise(conn):
    rules.apply_reply(conn, NOW, item("INV-101", "promise", [("2026-12-30", 75090)]))
    rules.apply_reply(conn, NOW, item("INV-101", "other"))
    assert inv(conn, "INV-101")["status"] == "promised"


def test_promise_breaks_only_after_the_day_ends(conn):
    rules.apply_reply(conn, NOW, item("INV-101", "promise", [("2026-12-30", 75090)]))
    rules.check_promises(conn, datetime(2026, 12, 30, 23, 59))
    assert inv(conn, "INV-101")["status"] == "promised"
    rules.check_promises(conn, datetime(2026, 12, 31))
    assert inv(conn, "INV-101")["status"] == "promise_passed"


def test_only_a_person_ends_a_dispute(conn):
    rules.apply_reply(conn, NOW, item("INV-103", "dispute", reason="damaged"))
    rules.apply_reply(conn, NOW, item("INV-103", "promise", [("2026-12-30", 78110)]))
    assert inv(conn, "INV-103")["status"] == "disputed"
    rules.apply_reply(conn, NOW, item("INV-103", "paid"))
    assert inv(conn, "INV-103")["status"] == "confirming"
    act(conn, "INV-103", "not_received")
    assert inv(conn, "INV-103")["status"] == "disputed"
    act(conn, "INV-103", "resolve")
    row = inv(conn, "INV-103")
    assert (row["status"], row["next_step"], row["round"], row["dispute"]) == ("chasing", 0, 2, None)


def test_part_payment_then_balance_promise(conn):
    rules.apply_reply(conn, NOW, item("INV-121", "paid", [("2026-12-31", 170900)], paid=200000))
    assert act(conn, "INV-121", "received", amount=200000) is None
    row = inv(conn, "INV-121")
    assert (row["status"], row["outstanding"]) == ("promised", 170900)


def test_instalments(conn):
    rules.apply_reply(conn, NOW, item("INV-143", "promise", [("2026-12-28", 50000), ("2027-01-10", 36610)]))
    act(conn, "INV-143", "received", amount=50000)
    rules.check_promises(conn, datetime(2026, 12, 29))
    assert inv(conn, "INV-143")["status"] == "promised"
    rules.check_promises(conn, datetime(2027, 1, 11))
    assert inv(conn, "INV-143")["status"] == "promise_passed"


def test_tds_shortfall(conn):
    rules.apply_reply(conn, NOW, item("INV-119", "paid", paid=40670))
    act(conn, "INV-119", "received", amount=40670, settles=True)
    assert (inv(conn, "INV-119")["status"], inv(conn, "INV-119")["outstanding"]) == ("paid", 0)


def test_person_action_guards(conn):
    rules.apply_reply(conn, NOW, item("INV-101", "promise", [("2026-12-30", 75090)]))
    rules.check_promises(conn, datetime(2027, 1, 1))
    old = inv(conn, "INV-101")["version"]
    assert "note" in act(conn, "INV-101", "close")
    assert act(conn, "INV-101", "received", amount=-5)
    assert act(conn, "INV-101", "received", amount=99999999)
    assert act(conn, "INV-101", "resolve")
    assert act(conn, "INV-101", "resume") is None
    assert "changed" in rules.person_action(conn, NOW, "INV-101", "resume", old)


# ---------- timing ----------

def test_playbook_timing_and_silence(conn):
    no = "INV-101"
    due = lambda t: no in [i["invoice_no"] for i in rules.due_invoices(conn, t, STEPS)]
    assert due(NOW)
    mark_step(conn, no, 1, NOW)
    assert not due(NOW + timedelta(days=2, hours=23)) and due(NOW + timedelta(days=3))
    mark_step(conn, no, 2, NOW + timedelta(days=3))
    assert not due(NOW + timedelta(days=6)) and due(NOW + timedelta(days=7))
    mark_step(conn, no, 3, NOW + timedelta(days=7))
    rules.check_silence(conn, NOW + timedelta(days=9), STEPS)
    assert inv(conn, no)["status"] == "chasing"
    rules.check_silence(conn, NOW + timedelta(days=10), STEPS)
    assert inv(conn, no)["status"] == "no_reply" and "No reply" in inv(conn, no)["reason"]


def test_unread_reply_holds_emails(conn):
    conn.execute("INSERT INTO replies (message_id, customer, state) VALUES ('x', 'Sharma Traders', 'check')")
    due = [i["invoice_no"] for i in rules.due_invoices(conn, NOW, STEPS)]
    assert "INV-101" not in due and "INV-103" in due


def test_clock(conn):
    clock.init(conn)
    start = clock.now(conn)
    assert clock.paused(conn) and start == datetime(2026, 12, 21, 9)
    clock.set_speed(conn, 0.1)
    clock.set_paused(conn, False)
    time.sleep(0.05)
    assert clock.now(conn) > start + timedelta(hours=6)
    clock.set_paused(conn, True)
    clock.jump(conn, datetime(2027, 1, 5))
    clock.jump(conn, datetime(2026, 1, 5))      # never backwards
    assert clock.now(conn) == datetime(2027, 1, 5)


# ---------- email ----------

def mail(conn, sender, to="agent@test.local", subject="Hi", body="Paid.", **headers):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = sender, to, subject, f"<{time.time_ns()}@x>"
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content(body)
    return mailbox.parse(m)


def test_matching(conn):
    sharma, tag = "sharma.traders@example.com", "agent+inv-101@test.local"
    assert agent.match(conn, mail(conn, sharma, tag)) == ("Sharma Traders", ["INV-101"], "")
    # Gmail replies from the base address, without the + part
    conn.execute("UPDATE invoices SET email='demo+sharma@gmail.com' WHERE customer='Sharma Traders'")
    assert agent.match(conn, mail(conn, "demo@gmail.com", tag)) == ("Sharma Traders", ["INV-101"], "")
    conn.execute("UPDATE invoices SET email=? WHERE customer='Sharma Traders'", (sharma,))
    assert agent.match(conn, mail(conn, sharma)) == ("Sharma Traders", [], "")
    assert agent.match(conn, mail(conn, sharma, subject="inv 102 query"))[1] == ["INV-102"]
    assert agent.match(conn, mail(conn, sharma, "agent+inv-103@test.local"))[0] is None
    assert agent.match(conn, mail(conn, "x@y.com", body="about INV-103"))[2].endswith("unknown address")
    assert agent.match(conn, mail(conn, "news@shop.com", body="sale"))[2] == "ignore"


def test_duplicate_and_empty_mail(conn):
    clock.init(conn)
    m = mail(conn, "sharma.traders@example.com", "agent+inv-101@test.local")
    agent.store_mail(conn, m)
    agent.store_mail(conn, m)
    agent.store_mail(conn, mail(conn, "sharma.traders@example.com", body="\n"))
    assert [r["state"] for r in conn.execute("SELECT state FROM replies")] == ["new", "check"]


def test_quotes_are_removed():
    text = ("Will pay Friday.\n\nOn Mon, 21 Dec 2026 at 09:00, Accounts Receivable\n<agent@x.com> wrote:\n\n"
            "> Dear Rakesh,\n> invoice INV-101\n")
    assert mailbox.strip_quotes(text) == "Will pay Friday."
    # Gmail can put "wrote:" alone on its own line
    assert mailbox.strip_quotes("Paid.\n\nOn Wed, 30 Dec 2026 at 10:40, Accounts Receivable <agent@x.com>\nwrote:\n\n> Dear") == "Paid."
    assert mailbox.strip_quotes("Ok\n\nFrom: AR <a@b.c>\nSent: Monday\nINV-101") == "Ok"
    assert mailbox.strip_quotes("On Friday we will pay.\nThanks") == "On Friday we will pay.\nThanks"


def test_html_only():
    m = EmailMessage()
    m["From"] = "a@b.c"
    m.set_content("<p>कल तक हो जाएगा</p><div class='gmail_quote'><div>INV-101</div> old</div><p>ok</p>", subtype="html")
    assert mailbox.parse(m)["body"] == "कल तक हो जाएगा\nok"


def test_failed_reads_reach_a_person(conn):
    clock.init(conn)
    agent.store_mail(conn, mail(conn, "sharma.traders@example.com", "agent+inv-101@test.local"))

    def broken(*_):
        raise agent.reader.ReadError("down")
    for _ in range(3):
        conn.execute("UPDATE replies SET retry_after=0")
        agent.process_replies(conn, broken)
    assert conn.execute("SELECT state FROM replies").fetchone()["state"] == "check"


def test_every_page_escapes_customer_text(conn):
    from followup import web
    clock.init(conn)
    conn.execute("INSERT INTO replies (message_id, customer, state, body, received_at)"
                 " VALUES ('x','Sharma Traders','check','<script>alert(1)</script>','2026-12-22T10:00:00')")
    rules.apply_reply(conn, NOW, item("INV-104", "dispute", reason="<b>x</b>"), 1)
    conn.commit()
    client = web.app.test_client()
    for tab in web.TABS:
        page = client.get(f"/?tab={tab}")
        assert page.status_code == 200 and b"<script>alert" not in page.data and b"<b>x</b>" not in page.data
    r = client.post("/reply/1", data={"type": "promise", "invoice": "INV-101", "date": "2026-12-30", "amount": "50,000"})
    assert r.status_code == 302 and inv(conn, "INV-101")["status"] == "promised"
    assert client.post("/clock", data={"action": "toggle"}, headers={"Origin": "http://evil.com"}).status_code == 403


@pytest.mark.parametrize("found, state, next_step", [(True, "sent", 1), (False, None, 0), (None, "sent", 1)])
def test_crash_while_sending(conn, monkeypatch, found, state, next_step):
    clock.init(conn)
    conn.execute("INSERT INTO sent (invoice_no, round, step, message_id, state) VALUES ('INV-101',1,0,'<m>','sending')")
    monkeypatch.setattr(mailbox, "was_sent", lambda _: found)
    agent.recover(conn, STEPS)
    row = conn.execute("SELECT state FROM sent").fetchone()
    assert (row and row["state"], inv(conn, "INV-101")["next_step"]) == (state, next_step)


def test_bounce_goes_to_a_person(conn):
    clock.init(conn)
    conn.execute("INSERT INTO sent (invoice_no, round, step, message_id, state) VALUES ('INV-101',1,0,'<m@x>','sent')")
    agent.store_mail(conn, mail(conn, "mailer-daemon@googlemail.com", body="Address not found\nMessage-ID: <m@x>"))
    assert inv(conn, "INV-101")["status"] == "no_reply" and "bounced" in inv(conn, "INV-101")["reason"]


def test_part_paid_is_never_only_a_promise(conn):
    parsed = {"items": [item("INV-104", "promise", [{"date": "2027-01-05", "amount": None}], paid=65140)]}
    got = prepare(conn, "Patel Packaging", parsed, ["INV-104"])[0]
    assert (got["type"], got["paid_amount"], got["promises"]) == ("paid", 65140, [("2027-01-05", 65140)])


def test_spam_folder(conn):
    clock.init(conn)
    agent.store_mail(conn, mail(conn, "x@y.com", body="WIN! INV-103"), spam=True)
    agent.store_mail(conn, mail(conn, "x@y.com", body="sale"), spam=True)
    assert not conn.execute("SELECT 1 FROM replies").fetchone()
    agent.store_mail(conn, mail(conn, "sharma.traders@example.com", "agent+inv-101@test.local"), spam=True)
    assert conn.execute("SELECT customer FROM replies").fetchone()["customer"] == "Sharma Traders"


def test_speed_can_change_while_running(conn):
    from followup import web
    clock.init(conn)
    client = web.app.test_client()
    client.post("/clock", data={"action": "toggle"})
    before = clock.now(conn)
    client.post("/clock", data={"action": "speed", "day_seconds": "5"})
    after = clock.now(conn)
    assert after - before < timedelta(hours=1)      # the date carries on, it does not jump
    time.sleep(0.2)
    moved = clock.now(conn) - after                 # 0.2 s at 5 s a day is about 58 minutes
    assert timedelta(minutes=50) < moved < timedelta(minutes=90)
    for bad in ("0", "-5", "abc", "nan", "999999"):
        client.post("/clock", data={"action": "speed", "day_seconds": bad})
        assert db.get(conn, "day_seconds") == "5.0", bad


def test_inbox_and_spam_are_read_in_order(conn, monkeypatch):
    clock.init(conn)

    def raw(text, minute):
        m = EmailMessage()
        m["From"], m["To"], m["Message-ID"] = "sharma.traders@example.com", "agent+inv-101@test.local", f"<{minute}@x>"
        m["Date"] = f"Wed, 30 Dec 2026 10:{minute}:00 +0530"
        m.set_content(text)
        return m
    folders = {"INBOX": [(7, raw("second", 20)), (8, raw("third", 30))], "Junk": [(3, raw("first", 10))]}
    monkeypatch.setattr(mailbox, "imap", lambda: None)
    monkeypatch.setattr(mailbox, "special_folder", lambda *_: "Junk")
    monkeypatch.setattr(mailbox, "fetch", lambda _, folder, *__: ("1", 0, folders[folder]))
    monkeypatch.setattr(agent, "_box", None)
    agent.fetch_replies(conn)
    assert [r["body"] for r in conn.execute("SELECT body FROM replies ORDER BY id")] == ["first", "second", "third"]
    assert (db.get(conn, "inbox_uid"), db.get(conn, "spam_uid")) == ("8", "3")


@pytest.mark.parametrize("bad", [
    {"items": [{"invoice_no": "INV-101", "type": "paid", "reason": "", "paid_amount": "lots"}]},
    {"items": [{"invoice_no": "INV-101", "type": "promise", "reason": 5, "promises": "soon"}]},
    {"items": ["INV-101"]},
])
def test_nonsense_from_the_llm_reaches_a_person(conn, bad):
    clock.init(conn)
    agent.store_mail(conn, mail(conn, "sharma.traders@example.com", "agent+inv-101@test.local"))
    agent.process_replies(conn, lambda *_: bad)
    assert conn.execute("SELECT state FROM replies").fetchone()["state"] == "check"
    assert inv(conn, "INV-101")["status"] == "chasing"


def test_broken_email_does_not_block_others(conn, monkeypatch):
    clock.init(conn)
    good = EmailMessage()
    good["From"], good["To"], good["Message-ID"] = "sharma.traders@example.com", "agent@test.local", "<g@x>"
    good.set_content("Paid INV-101")
    monkeypatch.setattr(mailbox, "imap", lambda: None)
    monkeypatch.setattr(mailbox, "special_folder", lambda *_: None)
    monkeypatch.setattr(mailbox, "fetch", lambda *_: ("1", 0, [(1, None), (2, good)]))
    monkeypatch.setattr(agent, "_box", None)
    agent.fetch_replies(conn)
    assert conn.execute("SELECT count(*) FROM replies").fetchone()[0] == 1
    assert db.get(conn, "inbox_uid") == "2"


def test_numeric_dates_are_double_checked(conn):
    assert rules.numeric_dates("12/1 tak", NOW) == {"2027-01-12"}
    assert rules.numeric_dates("3-1-27 or 05/01/2027", NOW) == {"2027-01-03", "2027-01-05"}
    for text in ("INV-126", "30/2", "invoice of 28/9", "98-765-43210", "2-3 working days", "Rs 48/kg"):
        assert not rules.numeric_dates(text, NOW), text
    wrong = {"items": [item("INV-101", "promise", [{"date": "2027-01-02", "amount": None}])]}
    with pytest.raises(rules.NeedsPerson):
        prepare(conn, "Sharma Traders", wrong, ["INV-101"], "12/1 tak ho jayega")
    right = {"items": [item("INV-101", "promise", [{"date": "2027-01-12", "amount": None}])]}
    assert prepare(conn, "Sharma Traders", right, ["INV-101"], "12/1 tak ho jayega")[0]["type"] == "promise"


def test_busy_llm_makes_replies_wait_not_fail(conn):
    clock.init(conn)
    for no in ("INV-103", "INV-108"):
        agent.store_mail(conn, mail(conn, inv(conn, no)["email"], f"agent+{no.lower()}@test.local"))
    calls = []

    def busy(reply, *_):
        calls.append(reply["hints"])
        raise agent.reader.Busy("429")
    for _ in range(5):
        conn.execute("UPDATE replies SET retry_after=0")
        agent.process_replies(conn, busy)
    assert calls == ["INV-103"] * 5         # stops at the first, in order
    assert {r["state"] for r in conn.execute("SELECT state FROM replies")} == {"new"}
    conn.execute("UPDATE replies SET retry_after=0")
    agent.process_replies(conn, lambda r, *_: {"items": [item(r["hints"], "dispute")]})
    assert inv(conn, "INV-103")["status"] == inv(conn, "INV-108")["status"] == "disputed"


# ---------- malicious replies ----------

def untouched(conn):
    return all(r["status"] == "chasing" and r["outstanding"] == r["amount"] and r["version"] == 0
               for r in conn.execute("SELECT * FROM invoices"))


@pytest.mark.parametrize("sender, headers", [
    ("stranger@evil.com", {}),
    ("sharma.traders@example.com", {"Authentication_Results": "mx.google.com; spf=fail; dmarc=fail"}),
])
def test_impersonation_changes_nothing(conn, sender, headers):
    clock.init(conn)
    agent.store_mail(conn, mail(conn, sender, "agent+inv-101@test.local", body="Paid.", **headers))
    agent.process_replies(conn, lambda *_: pytest.fail("must not reach the LLM"))
    assert conn.execute("SELECT state FROM replies").fetchone()["state"] == "check"
    assert untouched(conn)
    # and a stranger can't put the customer's reminders on hold
    assert "INV-101" in [i["invoice_no"] for i in rules.due_invoices(conn, NOW, STEPS)]


@pytest.mark.parametrize("fooled", [
    {"suspicious": True, "items": [item("INV-101", "paid")]},
    {"items": [item("INV-101", "paid"), item("INV-103", "paid")]},          # reaches for another customer
    {"items": [{**item("INV-101", "closed"), "action": "mark_paid"}]},      # invents an action
    {"items": [item("INV-101", "promise", [{"date": "2027-12-01", "amount": None}])]},
    {"items": [item("INV-101", "promise", [{"date": "2026-12-30", "amount": -1}])]},
])
def test_a_fooled_llm_changes_nothing(conn, fooled):
    clock.init(conn)
    agent.store_mail(conn, mail(conn, "sharma.traders@example.com", "agent+inv-101@test.local"))
    agent.process_replies(conn, lambda *_: fooled)
    assert conn.execute("SELECT state FROM replies").fetchone()["state"] == "check"
    assert untouched(conn)


def test_no_reply_can_ever_pay_or_close_an_invoice(conn):
    for kind in ("promise", "dispute", "paid", "other"):
        for start in rules.LABELS:
            db.update_invoice(conn, "INV-101", status=start, outstanding=75090)
            rules.apply_reply(conn, NOW, item("INV-101", kind, [("2026-12-30", 75090)] if kind == "promise" else (),
                                              paid=75090 if kind == "paid" else None))
            row = inv(conn, "INV-101")
            assert row["outstanding"] == 75090 and row["email"] == "sharma.traders@example.com"
            assert row["status"] not in rules.CLOSED or row["status"] == start


def test_moving_the_date_again_and_again_is_flagged(conn):
    for n in range(3):
        rules.apply_reply(conn, NOW, item("INV-101", "promise", [(f"2026-12-{27 + n}", 75090)]), reply_id=n + 1)
    assert "3 payment dates" in inv(conn, "INV-101")["flag"]


def test_unverified_customer_in_spam_is_not_lost(conn):
    clock.init(conn)
    agent.store_mail(conn, mail(conn, "sharma.traders@example.com", "agent+inv-101@test.local",
                                Authentication_Results="mx.google.com; dmarc=fail"), spam=True)
    assert conn.execute("SELECT state FROM replies").fetchone()["state"] == "check"
    assert untouched(conn)


# ---------- new threads and other people replying ----------

def test_new_email_instead_of_a_reply(conn):
    kaveri = "accounts.kaveri@example.com"
    # one open invoice: no need to name it. Several: the LLM must find it named, or a person sorts it
    assert agent.match(conn, mail(conn, kaveri, body="We have paid")) == ("Kaveri Steel Works", ["INV-103"], "")
    assert agent.match(conn, mail(conn, "sharma.traders@example.com", body="paid inv 102")) == (
        "Sharma Traders", ["INV-102"], "")
    assert agent.match(conn, mail(conn, "sharma.traders@example.com", body="We have paid")) == ("Sharma Traders", [], "")
    assert agent.match(conn, mail(conn, kaveri, body="INV-101 is paid"))[0] is None     # not theirs


def test_new_email_from_a_shared_inbox(conn):
    for r in conn.execute("SELECT * FROM invoices").fetchall():
        db.update_invoice(conn, r["invoice_no"], email="demo+" + r["email"].split("@")[0] + "@gmail.com")
    assert agent.match(conn, mail(conn, "demo@gmail.com", body="INV-103 coils damaged")) == (
        "Kaveri Steel Works", ["INV-103"], "")
    customer, _, note = agent.match(conn, mail(conn, "demo@gmail.com", body="We have paid"))
    assert customer is None and "which customer" in note
    assert agent.match(conn, mail(conn, "other@gmail.com", body="INV-103 paid"))[2] == agent.UNKNOWN


def test_someone_else_replies(conn):
    tag = "agent+inv-103@test.local"
    conn.execute("UPDATE invoices SET email='accounts@kaveristeel.com' WHERE customer='Kaveri Steel Works'")
    assert agent.match(conn, mail(conn, "boss@kaveristeel.com", tag)) == ("Kaveri Steel Works", ["INV-103"], "")
    assert agent.match(conn, mail(conn, "boss@kaveristeel.com.evil.com", tag))[2] == agent.OTHER_SENDER
    assert agent.match(conn, mail(conn, "boss@kaveristeel.com", tag, Authentication_Results="mx; dmarc=fail"))[2] == agent.FORGED
    # a shared or public domain proves nothing
    assert agent.match(conn, mail(conn, "boss@example.com", "agent+inv-101@test.local"))[2] == agent.OTHER_SENDER
    conn.execute("UPDATE invoices SET email='kaveri@gmail.com' WHERE customer='Kaveri Steel Works'")
    assert agent.match(conn, mail(conn, "stranger@gmail.com", tag))[2] == agent.OTHER_SENDER


def test_jump_waits_for_work_that_is_due(conn):
    from followup import web
    clock.init(conn)
    client, start = web.app.test_client(), clock.now(conn)
    assert "message=" in client.post("/clock", data={"action": "jump"}).location     # first reminders not sent yet
    assert clock.now(conn) == start
    for r in conn.execute("SELECT invoice_no FROM invoices").fetchall():
        mark_step(conn, r["invoice_no"], 1, start)
    conn.commit()
    assert "message=" not in client.post("/clock", data={"action": "jump"}).location
    assert clock.now(conn) == start + timedelta(days=3)
    rules.apply_reply(conn, NOW, item("INV-101", "promise", [("2026-12-22", 75090)]))
    assert rules.catching_up(conn, start + timedelta(days=2), STEPS)

"""Weak spots found by going through the agent looking for ways to break it."""
import smtplib
import ssl
import os
import re
import subprocess
import sys
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from followup import agent, clock, config, db, mailbox, reader, rules
from tests.test_agent import NOW, STEPS, act, inv, item, mail, prepare


def test_invoice_written_in_words(conn):
    for text in ("about invoice 103", "Invoice no. 103", "invoice number: 103", "INV103", "invoice #103", "inv. 103"):
        assert agent.match(conn, mail(conn, "accounts.kaveri@example.com", subject=text))[1] == ["INV-103"], text
    assert agent.match(conn, mail(conn, "sharma.traders@example.com", body="Invoice 102 is paid"))[1] == ["INV-102"]


def test_helpdesk_reply_marked_automatic_is_still_read(conn):
    """Ticket systems mark even a person's answer as automatic."""
    clock.init(conn)
    m = mail(conn, "accounts.kaveri@example.com", "agent+inv-103@test.local", body="2 coils damaged",
             Auto_Submitted="auto-generated")
    agent.store_mail(conn, m)
    agent.process_replies(conn, lambda *_: {"items": [item("INV-103", "dispute")]})
    assert inv(conn, "INV-103")["status"] == "disputed"


def test_out_of_office_is_not_an_answer(conn):
    clock.init(conn)
    agent.store_mail(conn, mail(conn, "accounts.kaveri@example.com", "agent+inv-103@test.local",
                                body="Out of office", Auto_Submitted="auto-replied"))
    agent.process_replies(conn, lambda *_: {"items": [item("INV-103", "other")]})
    assert conn.execute("SELECT type FROM reply_invoices").fetchone()["type"] == "auto"


def bounce(conn, action, sender="mailer-daemon@googlemail.com", **headers):
    clock.init(conn)
    conn.execute("INSERT INTO sent (invoice_no, round, step, message_id, state) VALUES ('INV-101',1,0,'<m@x>','sent')")
    agent.store_mail(conn, mail(conn, sender, body=f"Action: {action}\nStatus: 4.4.1\nMessage-ID: <m@x>", **headers))
    return inv(conn, "INV-101")["status"]


def test_delay_notice_is_not_a_bounce(conn):
    assert bounce(conn, "delayed") == "chasing"


def test_forged_bounce_is_ignored(conn):
    assert bounce(conn, "failed", Authentication_Results="mx.google.com; dmarc=fail") == "chasing"


def test_temporary_refusal_is_retried(conn, monkeypatch):
    clock.init(conn)

    class Server:
        def send_message(self, m): raise smtplib.SMTPRecipientsRefused({m["To"]: (451, b"try later")})
        def quit(self): pass
    monkeypatch.setattr(mailbox, "smtp", Server)
    with pytest.raises(smtplib.SMTPException):
        agent.send_due(conn, STEPS)
    assert inv(conn, "INV-101")["status"] == "chasing"
    assert conn.execute("SELECT count(*) FROM sent").fetchone()[0] == 0


def test_met_promise_does_not_linger(conn):
    """Promised 20,000 of 38,470 and paid exactly that: the promise is kept, the rest is chased."""
    rules.apply_reply(conn, NOW, item("INV-107", "promise", [("2026-12-25", 20000)]))
    act(conn, "INV-107", "received", amount=20000)
    row = inv(conn, "INV-107")
    assert (row["status"], row["outstanding"]) == ("chasing", 18470)
    assert conn.execute("SELECT state FROM promises").fetchone()["state"] == "kept"


def test_new_flag_keeps_the_old_one(conn):
    rules.apply_reply(conn, NOW, item("INV-101", "other", flag="Wants us to stop emailing"))
    rules.apply_reply(conn, NOW, item("INV-101", "other", flag="Asks for a copy"))
    assert "stop emailing" in inv(conn, "INV-101")["flag"] and "copy" in inv(conn, "INV-101")["flag"]


def test_payment_that_fits_other_invoices_is_pointed_out(conn):
    """Sample 32 sent as a reply to one invoice only, without naming the others."""
    got = prepare(conn, "Trident Hardware Mart", {"items": [item("INV-132", "paid", paid=167610)]}, ["INV-132"])
    assert "INV-133 + INV-134" in got[0]["reason"]


def test_same_payment_is_not_counted_on_every_invoice(conn):
    items = [item(no, "paid", paid=167610) for no in ("INV-132", "INV-133", "INV-134")]
    got = {i["invoice_no"]: (i["type"], i["paid_amount"]) for i in
           prepare(conn, "Trident Hardware Mart", {"items": items}, ["INV-132"], "INV-132, 133, 134")}
    assert got["INV-133"] == ("paid", 35950) and got["INV-134"] == ("paid", 131660) and got["INV-132"][0] != "paid"


def test_promise_on_a_paid_invoice_is_only_logged(conn):
    act(conn, "INV-103", "received")
    got = prepare(conn, "Kaveri Steel Works",
                  {"items": [item("INV-103", "promise", [{"date": "2026-12-30", "amount": None}])]}, ["INV-103"])
    assert got[0]["type"] == "other"


def test_jump_waits_for_a_reply_being_read(conn):
    now = NOW
    for r in conn.execute("SELECT invoice_no FROM invoices").fetchall():
        db.update_invoice(conn, r["invoice_no"], next_step=1, last_sent_at=now.isoformat())
    assert not rules.catching_up(conn, now, STEPS)
    conn.execute("INSERT INTO replies (message_id, customer, state) VALUES ('x', 'Sharma Traders', 'new')")
    assert rules.catching_up(conn, now, STEPS)


def test_other_host_names_are_refused(conn):
    """A website can point its own name at 127.0.0.1 to reach the workspace."""
    from followup import web
    clock.init(conn)
    client = web.app.test_client()
    assert client.get("/", headers={"Host": "evil.com:5050"}).status_code == 403
    assert client.get("/", headers={"Host": "127.0.0.1:5050"}).status_code == 200


def test_second_copy_refuses_to_start(tmp_path):
    """Two copies would send everything twice, and --reset would delete the data of the first."""
    class Page(BaseHTTPRequestHandler):
        pass
    first = HTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=first.serve_forever, daemon=True).start()
    data = tmp_path / "agent.db"
    data.write_text("precious")
    env = {**os.environ, "PORT": str(first.server_port), "DB_PATH": str(data), "IMAP_HOST": "127.0.0.1", "IMAP_PORT": "1"}
    try:
        out = subprocess.run([sys.executable, "run.py", "--reset"], cwd=config.ROOT, env=env, timeout=8,
                             capture_output=True, text=True)
        assert out.returncode != 0 and "already running" in out.stderr
        assert data.read_text() == "precious"
    except subprocess.TimeoutExpired:
        pytest.fail("a second copy started")
    finally:
        first.shutdown()


def test_busy_then_one_error_is_not_giving_up(conn):
    clock.init(conn)
    agent.store_mail(conn, mail(conn, "accounts.kaveri@example.com", "agent+inv-103@test.local"))

    def fail(kind):
        conn.execute("UPDATE replies SET retry_after=0")
        def read(*_): raise kind("x")
        agent.process_replies(conn, read)
    for _ in range(5):
        fail(agent.reader.Busy)
    fail(agent.reader.ReadError)
    assert conn.execute("SELECT state FROM replies").fetchone()["state"] == "new"


def test_flood_from_one_customer(conn):
    """One sender must not use up the LLM quota for everyone."""
    clock.init(conn)
    calls = []
    for _ in range(config.MAX_REPLIES_PER_HOUR + 5):
        agent.store_mail(conn, mail(conn, "accounts.kaveri@example.com", "agent+inv-103@test.local", body="Ok"))
    agent.process_replies(conn, lambda *_: calls.append(1) or {"items": [item("INV-103", "other")]})
    assert len(calls) <= 30


def test_no_internet_means_wait(monkeypatch):
    def down(*_, **__): raise urllib.error.URLError("no network")
    monkeypatch.setattr(reader.urllib.request, "urlopen", down)
    with pytest.raises(reader.Busy):
        reader.read({"customer": "c", "hints": "", "attachments": "", "body": "x"}, [], [], NOW)


def test_this_week_never_ends_in_the_past():
    """The calendar starts with yesterday, so on a Monday the LLM picked the Sunday before."""
    reply = {"customer": "c", "hints": "", "attachments": "", "body": "Paying this week"}
    for day, end in ((21, 27), (22, 27), (27, 27), (28, 3)):
        prompt = reader.build_prompt(reply, [], [], NOW.replace(day=day))
        assert re.search(r"End of this week: Sunday \d{4}-\d\d-(\d\d)", prompt).group(1) == f"{end:02}"


def test_start_over_from_the_page(conn):
    from followup import web
    clock.init(conn)
    agent.store_mail(conn, mail(conn, "accounts.kaveri@example.com", "agent+inv-103@test.local", body="damaged"))
    agent.process_replies(conn, lambda *_: {"items": [item("INV-103", "dispute")]})
    with conn:
        clock.set_paused(conn, False)
        db.put(conn, "inbox_uid", 7)
    web.app.test_client().post("/clock", data={"action": "start_over"})
    assert inv(conn, "INV-103")["status"] == "disputed"     # the page only asks, the loop does it
    agent.start_over(conn)
    assert inv(conn, "INV-103")["status"] == "chasing" and clock.paused(conn)
    assert conn.execute("SELECT count(*) FROM replies").fetchone()[0] == 0
    assert db.get(conn, "inbox_uid") is None and db.get(conn, "start_over") is None


def test_no_start_over_in_real_time(conn):
    from followup import web
    clock.init(conn)
    with conn:
        clock.set_speed(conn, clock.REAL_TIME)
    web.app.test_client().post("/clock", data={"action": "start_over"})
    assert db.get(conn, "start_over") is None


def test_lump_sum_sent_on_one_invoice_finds_the_others(conn):
    text = "we have released Rs 1,67,610 today. Remaining by end of January."
    for amount, lump in ((35950, 167610), (167610, None)):      # the LLM fills in either field
        parsed = {"items": [item("INV-133", "paid", [{"date": "2027-01-31"}], amount)], "lump_sum_paid": lump}
        got = {i["invoice_no"]: (i["type"], i["paid_amount"], i["promises"])
               for i in prepare(conn, "Trident Hardware Mart", parsed, ["INV-133"], text)}
        assert got == {"INV-132": ("promise", None, [("2027-01-31", 584590)]),
                       "INV-133": ("paid", 35950, []), "INV-134": ("paid", 131660, [])}
    parsed = {"items": [item("INV-133", "paid", [{"date": "2027-01-31"}], 99999)], "lump_sum_paid": None}
    with pytest.raises(rules.NeedsPerson, match="more than is owed on INV-133"):
        prepare(conn, "Trident Hardware Mart", parsed, ["INV-133"], text)


def test_card_shows_status_and_history_has_the_words(conn):
    from followup import web
    clock.init(conn)
    agent.store_mail(conn, mail(conn, "accounts.kaveri@example.com", "agent+inv-103@test.local", body="2 coils damaged"))
    agent.process_replies(conn, lambda *_: {"items": [item("INV-103", "dispute", reason="Damaged coils.")]})
    page = web.app.test_client().get("/").data.decode()
    card = re.sub(r"(?s)<details>.*?</details>", "", page)
    assert "Damaged coils." in card and "Last reply" in card
    assert "Due 30 Nov 2026, <b>21 days overdue" in card
    assert "2 coils damaged" not in card and "2 coils damaged" in page


def test_no_reply_is_corrected_when_they_write_later(conn):
    db.update_invoice(conn, "INV-103", status="no_reply", reason="All 3 emails sent. No reply from the customer")
    rules.apply_reply(conn, NOW, item("INV-103", "other", reason="They have a new address."), 1)
    got = inv(conn, "INV-103")
    assert got["status"] == "no_reply" and got["reason"] == "They replied after the last email: They have a new address."


def test_ignore_a_reply(conn):
    from followup import web
    clock.init(conn)
    conn.execute("INSERT INTO replies (message_id, customer, state, body, received_at)"
                 " VALUES ('x','Sharma Traders','check','hello','2026-12-22T10:00:00')")
    conn.commit()
    page = web.app.test_client()
    page.post("/reply/1", data={"type": "", "invoice": "INV-101"})
    assert conn.execute("SELECT state FROM replies").fetchone()[0] == "check"
    page.post("/reply/1", data={"type": "", "dismiss": "1"})
    assert conn.execute("SELECT state FROM replies").fetchone()[0] == "ignored"


def test_finished_invoices_are_listed_apart(conn):
    from followup import web
    clock.init(conn)
    db.update_invoice(conn, "INV-101", status="closed", reason="Written off")
    conn.commit()
    opened, finished = web.app.test_client().get("/?tab=invoices").data.decode().split("Paid or closed <")
    assert "INV-101" not in opened and "INV-101" in finished and "INV-102" in opened
    assert "42 invoices, Rs 98,13,270 outstanding" in opened       # a closed invoice is no longer counted


def test_one_reply_is_one_event(conn):
    from followup import web
    clock.init(conn)
    agent.store_mail(conn, mail(conn, "accounts.kaveri@example.com", "agent+inv-103@test.local", body="send a copy"))
    agent.process_replies(conn, lambda *_: {"items": [item("INV-103", "other", flag="Send a copy", reason="Wants a copy.")]})
    told = web.events(conn.execute("SELECT * FROM activity ORDER BY id"))
    assert [(e["who"], e["text"]) for e in told] == [("Customer", "“send a copy”")]
    assert told[0]["why"] == ["Read as: anything else", "Flagged for a person: Send a copy",
                              "Logged, chasing continues. Wants a copy."]
    assert "send a copy" in web.app.test_client().get("/?tab=activity").data.decode()


def send_with(conn, monkeypatch, refusal=None):
    """One round of sending, where the server answers INV-101 with this refusal."""
    out = []
    clock.init(conn)

    class Server:
        def send_message(self, m):
            if refusal and "INV-101" in m["Subject"]:
                raise refusal
            out.append(m)

        def quit(self): pass
    monkeypatch.setattr(mailbox, "smtp", Server)
    agent.send_due(conn, agent.load_playbook())
    return out


def test_one_refused_email_does_not_block_the_rest(conn, monkeypatch):
    sent = send_with(conn, monkeypatch, smtplib.SMTPDataError(550, b"5.7.1 looks like spam"))
    assert len(sent) == config.SEND_BATCH - 1
    row = db.invoice(conn, "INV-101")
    assert row["status"] == "no_reply" and "5.7.1 looks like spam" in row["reason"]


@pytest.mark.parametrize("refusal", [smtplib.SMTPDataError(550, b"5.4.5 Daily user sending limit exceeded"),
                                     smtplib.SMTPDataError(451, b"4.7.0 try later")])
def test_a_limit_or_temporary_refusal_is_retried(conn, monkeypatch, refusal):
    with pytest.raises(smtplib.SMTPException):
        send_with(conn, monkeypatch, refusal)
    assert db.invoice(conn, "INV-101")["status"] == "chasing"
    assert not conn.execute("SELECT 1 FROM sent").fetchone()


def test_follow_up_is_linked_to_the_first_email(conn, monkeypatch):
    first = send_with(conn, monkeypatch)[0]
    assert first["Date"] and first["Auto-Submitted"] == "auto-generated" and not first["References"]
    conn.execute("UPDATE invoices SET last_sent_at='2026-12-01T09:00:00' WHERE invoice_no='INV-101'")
    second = send_with(conn, monkeypatch)[0]
    assert "INV-101" in second["Subject"]
    assert second["In-Reply-To"] == second["References"] == first["Message-ID"]


def test_bounce_quoting_several_emails_is_logged_once(conn, monkeypatch):
    first = send_with(conn, monkeypatch)[0]
    conn.execute("UPDATE invoices SET last_sent_at='2026-12-01T09:00:00' WHERE invoice_no='INV-101'")
    second = send_with(conn, monkeypatch)[0]
    raw = f"Action: failed\nMessage-ID: {second['Message-ID']}\nReferences: {first['Message-ID']}"
    agent.store_mail(conn, {"sender": "mailer-daemon@x.com", "bounce": True, "forged": False, "raw_text": raw,
                            "sent_at": None, "message_id": "<b@x>", "body": ""})
    assert conn.execute("SELECT count(*) FROM activity WHERE kind='bounce'").fetchone()[0] == 1


def test_mail_server_certificate_is_checked(monkeypatch):
    seen = []
    monkeypatch.setattr(config, "MAIL_TLS", True)
    monkeypatch.setattr(mailbox.smtplib, "SMTP", lambda *a, **k: type("S", (), {
        "starttls": lambda self, context: seen.append(context), "login": lambda *a: None})())
    monkeypatch.setattr(mailbox.imaplib, "IMAP4_SSL", lambda *a, ssl_context, **k: seen.append(ssl_context) or type(
        "I", (), {"login": lambda *a: None})())
    mailbox.smtp(), mailbox.imap()
    assert len(seen) == 2 and all(c.verify_mode == ssl.CERT_REQUIRED and c.check_hostname for c in seen)

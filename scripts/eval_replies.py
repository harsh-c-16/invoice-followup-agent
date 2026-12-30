"""Score how the real LLM reads replies.

  python -m scripts.eval_replies             the 41 sample replies, against tests/expected.py
  python -m scripts.eval_replies 3 8 32      only these samples
  python -m scripts.eval_replies tricky      messy replies of our own, from tests/tricky.py
  python -m scripts.eval_replies tricky 1/2  the first of two halves
"""
import sys
import tempfile
import time
from datetime import datetime

from followup import config

config.DB_PATH = tempfile.mkdtemp() + "/eval.db"
config.CUSTOMER_INBOX, config.ONLY_CUSTOMERS = "", []

from followup import db          # noqa: E402  (must see the temporary database path)
from followup import reader      # noqa: E402
from followup import rules       # noqa: E402
from scripts import samples     # noqa: E402
from tests.expected import EXPECTED, PAID_AMOUNTS     # noqa: E402
from tests.tricky import TRICKY     # noqa: E402

RECEIVED = datetime(2026, 12, 22, 11, 0)


def read_patiently(n, reply, invoices, promises):
    for attempt in range(5):
        try:
            return reader.read(reply, invoices, promises, RECEIVED)
        except reader.ReadError as e:
            print(f"    {n}: {str(e)[:60]}; waiting", file=sys.stderr)
            time.sleep(10 * (attempt + 1))


def tricky(part="1/1"):
    conn = db.connect()
    db.init(conn)
    which, parts = (int(x) for x in part.split("/"))
    cases = list(enumerate(TRICKY, 1))[which - 1::parts]
    right = 0
    for n, (customer, no, body, types, dates, flag) in cases:
        invoices = conn.execute("SELECT * FROM invoices WHERE customer=?", (customer,)).fetchall()
        reply = {"customer": customer, "hints": no, "attachments": "", "body": body}
        parsed = read_patiently(n, reply, invoices, [])
        if parsed is None:
            print(f"{n:>2} FAILED TO READ  {body}")
            continue
        try:
            item = rules.prepare(parsed, invoices, [no], body, RECEIVED)[0]
            got = item["type"], item["promises"], item["flag"]
        except rules.NeedsPerson as e:
            got = "person", None, str(e)
        ok = got[0] in types.split() and (dates is None or got[1] is None or got[1] == dates) and (
            flag is None or got[0] == "person" or bool(got[2]) == flag)
        right += ok
        print(f"{n:>2} {'ok   ' if ok else 'WRONG'}  {body[:70]}\n          {got}", flush=True)
        time.sleep(3)
    print(f"\n{right} of {len(cases)} right with {config.GEMINI_MODEL}")


def main():
    if not config.GEMINI_API_KEY:
        raise SystemExit("GEMINI_API_KEY is not set")
    if sys.argv[1:2] == ["tricky"]:
        return tricky(*sys.argv[2:3])
    wanted = {int(a) for a in sys.argv[1:]}
    conn = db.connect()
    db.init(conn)
    right = total = 0
    for n, customer, invoice_nos, body in samples.load():
        if wanted and n not in wanted:
            continue
        total += 1
        invoices = conn.execute("SELECT * FROM invoices WHERE customer=?", (customer,)).fetchall()
        promises = conn.execute("SELECT * FROM promises WHERE state='active'").fetchall()
        reply = {"customer": customer, "hints": ", ".join(invoice_nos), "attachments": "", "body": body}
        parsed = read_patiently(n, reply, invoices, promises)
        if parsed is None:
            print(f"{n:>2} FAILED TO READ")
            continue
        try:
            items = rules.prepare(parsed, invoices, invoice_nos, body, RECEIVED)
        except rules.NeedsPerson as e:
            print(f"{n:>2} WRONG  sent to a person: {e}\n     {body}")
            continue
        got = {i["invoice_no"]: (i["type"], i["promises"], bool(i["flag"])) for i in items}
        ok = got == EXPECTED[n]
        if n in PAID_AMOUNTS:
            ok = ok and items[0]["paid_amount"] == PAID_AMOUNTS[n]
        right += ok
        print(f"{n:>2} {'ok   ' if ok else 'WRONG'}  {body[:80]}")
        if not ok:
            print(f"     expected {EXPECTED[n]}\n     got      {got}")
        with conn:
            for item in items:
                rules.apply_reply(conn, RECEIVED, item)
        time.sleep(4)       # free tier: a few requests per minute
    print(f"\n{right} of {total} right with {config.GEMINI_MODEL}")


if __name__ == "__main__":
    main()

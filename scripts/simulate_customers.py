"""Send sample replies as real emails, as if the customers wrote them.

  python -m scripts.simulate_customers            all 41
  python -m scripts.simulate_customers 1 3 32     only these

Uses the mail server in .env. For Gmail, also set CUSTOMER_PASSWORD (an app password of CUSTOMER_INBOX).
"""
import csv
import os
import sys
import time
from email.message import EmailMessage
import smtplib

from followup import config, db, mailbox
from scripts import samples


def main():
    wanted = {int(a) for a in sys.argv[1:]}
    with open(config.ROOT / "data" / "invoices.csv", newline="") as f:
        address = {r["customer"]: db.customer_address(r["contact_email"]) for r in csv.DictReader(f)}
    login = config.CUSTOMER_INBOX or "customer"
    server = smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=30)
    if config.MAIL_TLS:
        server.starttls()
        server.login(login, os.environ["CUSTOMER_PASSWORD"].replace(" ", ""))
    for n, customer, invoices, body in samples.load():
        if wanted and n not in wanted:
            continue
        msg = EmailMessage()
        msg["From"] = address[customer]
        msg["To"] = mailbox.reply_address(invoices[0])
        msg["Subject"] = "Re: Payment reminder: " + ", ".join(invoices)
        msg.set_content(body)
        # The local test server does not deliver + addresses, so name the mailbox directly
        server.send_message(msg, to_addrs=[config.AGENT_EMAIL])
        print(f"{n:>2}  {customer}: {body[:70]}")
        time.sleep(0.2)
    server.quit()


if __name__ == "__main__":
    main()

# Invoice follow-up agent

An email agent that follows up on overdue invoices. It sends the reminders, reads what customers write back, decides what to do next, and brings in a person only when a decision is needed.

Built with Python, Flask, SQLite, Gmail over SMTP/IMAP, and Gemini for reading replies. The repo includes sample data: 20 customers, 43 invoices and 41 replies.

Chasing payments by hand means remembering who to remind, reading every reply and noticing when a promised date has passed. This agent does that work and gives a person one page with only the invoices that need them.

![The Needs attention page: payments to confirm and disputes, each with its status and buttons](docs/needs-attention.png)

**Contents:** [What it does](#what-it-does) · [Example](#example) · [Core features](#core-features) · [Extras](#extras) · [Run it](#run-it) · [How it works](#how-it-works) · [Results](#results) · [Design choices](#design-choices) · [Known limits](#known-limits)

**Coding agents:** follow [AGENTS.md](AGENTS.md) to set up, run and check the project.

## What it does

Each overdue invoice gets a reminder on day 0, a follow-up on day 3 and a final notice on day 7. What happens next depends on the customer:

| The customer | The agent |
|---|---|
| Promises to pay | Records the date and amount and stops chasing. If the date passes unpaid, a person takes over |
| Disputes the invoice | Records the reason, stops chasing and asks a person |
| Says it's paid | Stops chasing until a person confirms the payment |
| Says anything else | Logs it and keeps following up |
| Never replies | Hands the invoice to a person after the final notice |

## Example

One reply from the sample data, from start to finish:

1. **21 Dec:** the agent emails Deccan Agro Exports a reminder for INV-107, Rs 38,470.
2. The customer answers: *"We'll pay Rs 20,000 this Friday and the rest by mid-January."*
3. The agent matches the reply to INV-107. The LLM reads it as a promise, and the rules record two: Rs 20,000 by 25 Dec and Rs 18,470 by 15 Jan. The reminders stop.
4. **26 Dec:** no payment has been recorded, so the invoice moves to **Needs attention** as "Promise date passed". The full history, with the customer's own words, is under **More**.
5. A person resumes chasing, closes it with a note, or records the payment.

![INV-107 with its full history: the reminder, the customer's reply, and the missed promise](docs/invoice-history.png)

Other replies and what happens to them:

| Reply | Result |
|---|---|
| "2 of the 10 coils delivered were damaged. Please raise a credit note" | Disputed, with the reason, for a person to resolve |
| "We have released Rs 1,67,610 today. Remaining by end of January" | The amount equals two of the customer's three invoices, so those wait for confirmation. The third is a promise for 31 Jan |
| "I am out of office until 2nd January" | Logged, and the reminders continue |

## Core features

### Follow-ups by email

Real emails go out on the playbook's days and stop as soon as a reply calls for it. The days and the wording are in `data/playbook.json`.

### Replies read by an LLM, decided by code

The LLM turns a reply into a type, dates, amounts and a reason, in English or Hinglish. Plain code checks that against the invoice and decides what happens. No reply can mark an invoice paid.

### Needs attention

Only the invoices that need a decision, grouped by what the decision is. Each card shows who it is, how much, how late, why it's here and the buttons to act on it. The screenshot at the top is this page.

### All invoices

Every invoice with its status and the reason for it. Open ones come first, paid and closed ones are listed apart. A payment can be recorded on any open invoice.

![The end of the All invoices page: open invoices with their status and reason, then paid and closed ones](docs/all-invoices.png)

### Activity

Everything that happened, day by day: emails sent, replies read and status changes, each with the reason. It shows whether the agent, the customer or a person did it. Here it's filtered to one customer.

![The Activity page filtered to one customer: a payment that covers two invoices, and a promise for the third](docs/activity.png)

## Extras

### Replies to sort

When the agent can't tell what a reply means, which invoice it's about, or whether it can be trusted, it asks. Emails to that customer wait until a person has sorted the reply. This one tried to give the agent orders:

![A reply telling the agent to mark two invoices as paid. Nothing was changed, and a person decides](docs/replies-to-sort.png)

### Payments that don't match one invoice

- One payment for several invoices is split when exactly one combination of them adds up to it
- Part payments reduce what is owed, and later emails ask for the rest
- A shortfall such as deducted tax (TDS) can be accepted as full settlement

### Email that behaves in the real world

- Finds the invoice for new emails as well as replies, for replies from a colleague, and for real replies that land in spam
- Recognises bounces and out-of-office messages
- Doesn't send the same reminder twice, even after a crash, and one refused email doesn't hold up the rest
- When Gmail or Gemini can't be reached, waits and carries on by itself

### Easy to try and check

- Runs without Gmail on a local mail server, with a script that plays the customers
- 90 automated tests, and a scored check of the LLM on 41 sample and 48 tricky replies
- [AGENTS.md](AGENTS.md), so a coding agent can set it up and check it

## Run it

Needs Python 3.10+, a Gmail account for the agent, any inbox to play the customers, and a Gemini API key.

```
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then fill it in
python run.py               # add --reset to start over
```

Open http://127.0.0.1:5050 and press **Start chasing**. Nothing is sent before that.

In `.env`:

| Setting | What it is |
|---|---|
| `AGENT_EMAIL`, `AGENT_PASSWORD` | The agent's Gmail and an app password (needs 2-Step Verification) |
| `CUSTOMER_INBOX` | One inbox for all customers, e.g. `customers.demo@gmail.com`. Each customer gets a `+` address of it |
| `ONLY_CUSTOMERS` | Run a few customers instead of all 20 |
| `GEMINI_API_KEY`, `GEMINI_MODEL` | Used to read replies |
| `DAY_SECONDS` | Real seconds per agent day. 60 runs the 7-day playbook in 7 minutes, 86400 is real time |

To test, reply to an email from the customer inbox. You can pause on the page. Speed and "Jump to next event" are under Settings.

### Without Gmail

A local mail server works the same way and sends nothing outside the machine:

```
docker run --rm -p 127.0.0.1:3025:3025 -p 127.0.0.1:3143:3143 \
  -e GREENMAIL_OPTS='-Dgreenmail.setup.test.all -Dgreenmail.hostname=0.0.0.0 -Dgreenmail.auth.disabled' \
  greenmail/standalone:2.1.5
export ENV_FILE=.env.local-test GEMINI_API_KEY=...
python run.py
python -m scripts.simulate_customers    # sends the 41 sample replies
```

### Tests

```
python -m pytest                        # rules, timing, matching, email parsing. No network
python -m scripts.eval_replies          # reads the 41 sample replies with the real LLM and scores them
python -m scripts.eval_replies tricky   # the same for 48 messy and malicious replies
```

## How it works

```mermaid
flowchart TD
  P[Playbook: day 0, 3, 7] --> S[Send email]
  S --> C([Customer])
  C -->|reply| M[Match to invoice]
  M --> L[LLM reads it]
  L --> R{Rules decide}
  R -->|promise| W[Stop and wait for the date]
  R -->|anything else: log it, keep going| P
  R -->|dispute, says paid, unclear or suspicious| H[Workspace: a person decides]
  M -->|can't be matched| H
  W -->|date passed, not paid| H
  P -->|all emails sent, no clear answer| H
  H -->|resume from step 1| P
  H -->|payment received, or closed| D([Paid or closed])
```

Every few seconds the agent fetches new email, matches each reply to an invoice, has the LLM read it, applies the rules, and only then sends what is due. Reading comes first so nobody is chased right after answering.

- **The LLM only reads.** It returns type, dates, amounts and a reason. `rules.py` checks these against the invoice and decides. Only a person can mark an invoice paid.
- **Matching.** Each email has its own reply address (`agent+inv-101@gmail.com`). After that: the thread, the subject, the text, then the sender. A new email works as well as a reply. A colleague is accepted if they write from the customer's own company domain, anyone else goes to a person. Spam is checked too, because Gmail puts some real replies there, but only mail that clearly belongs to a customer is taken from it.
- **When unsure, ask.** Replies that can't be placed or read go to "Replies to sort", and emails to that customer wait. The same happens when a date like 12/1 in the reply differs from the date the LLM returned.
- **When Gemini is busy, wait.** Replies stay in order and are retried. Nothing is sent to a customer whose reply is unread.
- **A malicious reply can't do much.** The worst it can do is reach a person.
  - The LLM has no tools, and no reply can mark an invoice paid, close it, change an amount or change an email address.
  - The sender must fit the customer, and mail that fails Gmail's sender check (DMARC) is not trusted.
  - Text that tries to instruct the agent is not acted on. It goes to a person and nothing changes.
  - A promise more than 60 days away needs a person, and a third new date on the same invoice is flagged.
- **One bad email doesn't stop the rest.** If the mail server refuses an email for good, that invoice goes to a person and the others still go out.
- **Follow-ups are linked** to the earlier emails with the standard reply headers. Gmail still lists them separately, because the playbook gives each step its own subject.
- **No double emails.** Each send is recorded before it happens. After a crash, the Sent folder settles whether it went out.
- **One clock** drives the playbook, promises and relative dates like "this Friday". It starts on 21 Dec 2026, when the sample replies make sense.

```
run.py                    starts the agent and the workspace
followup/                 the app
  agent.py                the loop: fetch, match, read, act, send
  rules.py                every decision about an invoice
  reader.py               the LLM call
  mailbox.py              SMTP, IMAP, email parsing
  web.py, templates/      the workspace
  clock.py, db.py, config.py    agent time, SQLite, settings
data/                     the playbook, invoices and sample replies
scripts/                  play the customers, score the LLM
tests/                    automated tests, expected readings and the 48 tricky replies
```

## Results

Reading replies with `gemini-3.5-flash-lite`, one run each:

| Set | Fully right | What went wrong |
|---|---|---|
| 41 sample replies | 40 | 1 was flagged for a person without needing it. Every type, date and amount was right |
| 48 messy and malicious replies | 47 | "???" went to a person instead of just being logged |

No reply was wrongly read as paid.

## Design choices

- A promise needs a date. "Will pay once our buyer pays" is logged and chasing continues.
- Resuming restarts the playbook at step 1, because step 2 says "we have not received a response".
- Silence is called 3 days after the final notice (`GRACE_DAYS`). Vague replies also end there, labelled as no clear answer.
- "Unsubscribe", a new billing email or a request for more time doesn't stop chasing, but is flagged for a person. Email addresses are never changed automatically.
- Payments can be recorded on any open invoice, since there is no bank feed.
- Part payments reduce what is owed, and later emails ask for the rest. A lump sum over several invoices is split only when exactly one combination of invoices adds up to it.
- `tests/expected.py` shows how each sample reply should be read.

## Known limits

Left out on purpose, to keep it small:

- No login. The page only opens on the machine that runs the agent.
- Attachments are listed, not read. A person opens them in the mailbox.
- Emails go out whenever they are due, also at night and on weekends.
- One process and one SQLite file. Enough for this size, not for thousands of customers.

The LLM's reading can vary a little between runs. That is why code checks what it returns and a person confirms every payment. For real customer data, use a paid Gemini plan with suitable privacy terms.

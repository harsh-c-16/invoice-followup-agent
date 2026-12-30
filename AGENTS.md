# Setup guide for coding agents

Steps to get this project running and check that it works. What it does and why is in `README.md`.

## Rules

- **Start with the local mail server.** Nothing leaves the machine. Use Gmail only if the user asks for it.
- Never ask for passwords or keys in chat, and never print or commit them. The user types them into `.env`, which git ignores.
- If `.env` already exists, don't overwrite it. Keep it and put `ENV_FILE=.env.local-test` in front of each `python` command below, with `GEMINI_API_KEY` set in the environment.
- With Gmail, let the user press **Start chasing**. It sends real emails.
- `--reset` deletes the current database. Ask first if there is a run worth keeping.

## Install

Needs Python 3.10+ and Docker.

```
python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
.venv/bin/python -m pytest -q
```

The tests need no network, key or `.env`. All should pass before you go on.

## Run locally

1. Start the mail server:

```
docker run -d --rm --name followup-mail -p 127.0.0.1:3025:3025 -p 127.0.0.1:3143:3143 \
  -e GREENMAIL_OPTS='-Dgreenmail.setup.test.all -Dgreenmail.hostname=0.0.0.0 -Dgreenmail.auth.disabled' \
  greenmail/standalone:2.1.5
```

2. Create the settings, then ask the user to add their Gemini key to the `GEMINI_API_KEY=` line in `.env`:

```
[ -e .env ] || { cp .env.local-test .env; echo 'GEMINI_API_KEY=' >> .env; }
```

3. Start the app. It keeps running, so use a background process:

```
.venv/bin/python run.py
```

4. Start chasing. Send this once, because `toggle` also pauses:

```
curl -s -o /dev/null -w '%{http_code}\n' -d action=toggle http://127.0.0.1:5050/clock
```

It answers 302. All 43 reminders go out within about a minute.

5. Send three customer replies: a promise, a dispute and a payment claim.

```
.venv/bin/python -m scripts.simulate_customers 1 3 5
```

Without numbers it sends all 41. That takes a few minutes to read and uses more of the Gemini quota.

## Check it

Wait about 30 seconds after the replies, then:

```
.venv/bin/python -c "
from followup import db
c = db.connect()
print('sent', c.execute('SELECT count(*) FROM sent').fetchone()[0])
for r in c.execute(\"SELECT invoice_no, status FROM invoices WHERE invoice_no IN ('INV-101','INV-103','INV-104')\"): print(*r)
print('last error:', db.get(c, 'last_error'))"
```

Expect at least 43 sent, INV-101 `promised`, INV-103 `disputed`, INV-104 `confirming`, and no error. Then give the user the link: http://127.0.0.1:5050

One agent day is 60 seconds, so later reminders keep going out while it runs. Pause it on the page.

## Stop

Stop the `run.py` process you started, then `docker stop followup-mail`.

## Use Gmail

The user needs a Gmail account for the agent with an app password (2-Step Verification must be on), and a second inbox to play the customers. If `.env` holds the local test settings from above, replace it with a copy of `.env.example`. Ask the user to fill it in, and set `ONLY_CUSTOMERS` to two or three names so that only a few emails go out. Then run `.venv/bin/python run.py --reset`.

## If something fails

| Problem | Fix |
|---|---|
| `Fix these in .env first` | The message lists the missing settings |
| `Port 5050 is in use` | The app may already be running. Don't start a second copy. For another program, set `PORT` in `.env` |
| Page shows a mail connection error | Check that the mail server container is up, or that the Gmail app password is right |
| Replies stay unread | Usually the Gemini limit. The agent waits and retries. Check the key and its daily quota |
| Nothing is sent | The clock is paused until **Start chasing** is pressed |

## Where to change things

The app is in `followup/`: `rules.py` holds every decision, `reader.py` the LLM prompt, `data/playbook.json` the emails and days, `config.py` the settings. Run the tests after any change.

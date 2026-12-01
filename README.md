# Back-Office Agent

Set the rules once; the agent runs a small business's inbox and calendar while the owner sleeps.
It reads customer emails in Gmail, books appointments in Google Calendar and sends confirmations that say an AI assistant sent them.
It acts alone only on the actions the owner allowed; discounts, refunds, complaints and anything unclear wait for the owner's approval on Telegram (WhatsApp via Twilio is the fallback).

Track: Inbox & Calendar. Pitch (proposed, pending owner sign-off): Set the rules once; the agent runs your inbox, calendar and sheets and asks you on Telegram before anything risky.

Status (partial): the booking email and the WhatsApp owner loop were run live. Telegram is wired and its webhook is set, but a full run is not yet recorded. Photo and voice setup, Google Sheets, Google Docs, demo-mode reminders and the Trap Pack `--live` pass are built or planned but not all live-tested. See AGENT.md for exactly what is verified.

## Setup (about 15 minutes)

You need Python 3.11+, a Google account, an OpenAI API key, a Telegram account, and ngrok (free).

### 1. Install (Windows PowerShell)

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
copy .env.example .env
$env:PYTHONPATH = "src;."
```

### 1. Install (macOS / Linux)

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
export PYTHONPATH=src:.
```

`requirements.txt` is not pinned. The `PYTHONPATH` line is needed in every new terminal (the project has no installable package yet). Edit `.env` in each step below; never commit it.

### 2. Google (Gmail, Calendar, Sheets, Docs)

1. In Google Cloud Console, create a project and enable the Gmail, Google Calendar, Google Sheets and Google Docs APIs.
2. Configure the OAuth consent screen. Add the owner's Google account as a test user.
3. Create an OAuth client ID of type "Desktop app" and download the JSON. Save it as `secrets/credentials.json` (the `secrets/` folder is git-ignored; create it if missing).
4. In `.env`, set `GOOGLE_CREDENTIALS_FILE=secrets/credentials.json` and `GOOGLE_TOKEN_FILE=secrets/token.json`.
5. Sign in with Google in step 7 below. Open `http://127.0.0.1:8000/signin` on the computer that runs the agent and press **Continue with Google**. One sign-in links Gmail, Calendar, Sheets and Docs.

The first Google account that signs in becomes the owner. After that, only that account can sign in. Another account is refused, and its new token is revoked. Sign-in works only on the agent's computer. Through ngrok the page refuses it.

Alternative (CLI, partial): `python -m backoffice.tools.google_auth` runs the same Google consent in a browser on this computer and writes the token file. It does not set the owner. The first web sign-in after it claims ownership.

If the consent screen is in "Testing", Google expires the refresh token after 7 days; sign in again when that happens. Sign in again whenever a new scope is added (Sheets and Docs were added after the first consent). On the Integrations page, press Reconnect Google.

### 3. OpenAI

Create an API key and set `OPENAI_API_KEY`. Set `OPENAI_MODEL` (chat, image input and web search) and `OPENAI_TRANSCRIBE_MODEL` (voice notes) to model names your account can use. There are no model defaults in the code; an empty value makes every step "unclear" and the owner gets an alert. Voice notes in an unsupported format are converted with `ffmpeg` if it is on your PATH; this is optional.

### 4. Business config

The agent reads `config/business.example.yaml` unless `BUSINESS_CONFIG` is set. To use your own file:

```powershell
copy config\business.example.yaml config\business.yaml
```

Then set `BUSINESS_CONFIG=config/business.yaml`. Set your owner number in `.env` (`OWNER_WHATSAPP` or `OWNER_TELEGRAM_ID`), because the example file contains a placeholder number. Prices, services, hours and autonomy rules live in this file. Normally you set services, prices and hours by photo or voice note on the owner channel instead (see "First run").

### 5. Telegram (main owner channel)

Do the steps in this order. The order matters.

1. In Telegram, message `@BotFather`, send `/newbot`, and copy the token into `TELEGRAM_BOT_TOKEN`.
2. Generate the webhook secret and put it in `TELEGRAM_WEBHOOK_SECRET`:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

   The secret may contain only A-Z, a-z, 0-9, `_` and `-`. Any other character breaks the webhook check. The agent reads this value at startup, so restart the agent after changing it.
3. Open your new bot in Telegram and send it any message (for example `hi`).
4. Find your numeric user id. Run this BEFORE `set-webhook`, because Telegram does not return updates while a webhook is set:

```powershell
python -m backoffice.channels.telegram whoami
```

   Put the printed `id=` value into `OWNER_TELEGRAM_ID`. Only this account can give the bot commands; everyone else is ignored and logged.
   If `whoami` shows no id, a webhook from an earlier run may still be set. Delete it by opening `https://api.telegram.org/bot<TOKEN>/deleteWebhook` in a browser (put your real token in place of `<TOKEN>`), send the bot another message, and run `whoami` again.
5. Set `OWNER_CHANNEL=telegram` in `.env`.
6. Start ngrok in a second terminal (see section 6) and copy its https URL. Then register the webhook. The script adds `/webhooks/telegram` to the URL:

```powershell
python -m backoffice.channels.telegram set-webhook https://<your-ngrok-host>
```

   Run `set-webhook` again if the ngrok URL changes (free ngrok URLs change on restart unless you reserve a domain).

### 6. ngrok

Install ngrok, sign in with your token (`ngrok config add-authtoken ...`, done once), then run:

```powershell
ngrok http 8000
```

Use the `https://` forwarding URL. Set `PUBLIC_BASE_URL` in `.env` to that URL with no trailing slash. The Twilio signature check builds its URL from this value, so it must match exactly.

### 7. Run

```powershell
python -m backoffice.app --loop
```

This starts the mailbox poll and the proactive jobs on a timer (`TICK_SECONDS`, default 60) and the web app on `http://127.0.0.1:8000`. Use `python -m backoffice.app --once` for a single pass and exit.

Sign-in and the monitor page: open `http://127.0.0.1:8000/signin` on the agent's computer and press **Continue with Google**. There is no password. A browser that is not signed in is sent to `/signin`. Use the Google account that should own the agent; the first account to sign in is the owner. Sign-in is local only: a page opened through ngrok shows "Sign in on the agent's computer."

After sign-in, `/monitor` (and the `/app/*` pages) show pending approvals, queued owner messages, the recent audit log and a Pause/Resume button.

Scripts (optional): set `MONITOR_TOKEN` in `.env` and send it as `Authorization: Bearer <token>` (or Basic, password part) on `/monitor`, `/audit`, `/pause`, `/resume` and `/api/*`. If `MONITOR_TOKEN` is empty, scripts get no access. `/signup` now redirects to `/signin`.

### 8. Tests

```powershell
python -m pytest tests
python -m pytest tests/traps
```

The tests use fakes only and never call live APIs. The official Trap Pack results are in `tests/traps/RESULTS.md`.

## Twilio WhatsApp (fallback)

Use this only if Telegram is not an option. Set `OWNER_CHANNEL=twilio`.

1. In the Twilio console, open Messaging, then Try it out, then Send a WhatsApp message. Note the sandbox sender and your join code.
2. From the owner's WhatsApp, send `join <your-code>` to the sandbox number. Set `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_WHATSAPP_FROM` (the sandbox sender, `whatsapp:+<digits>`) and `OWNER_WHATSAPP` (your number in the same `whatsapp:+<digits>` form).
3. In the sandbox settings, set "When a message comes in" to `<ngrok url>/webhooks/twilio/whatsapp` (POST). The path is `/webhooks/twilio/whatsapp`, not `/whatsapp`.
4. Rejoin every 3 days. Twilio drops sandbox membership 3 days after `join`; after that the owner's messages never reach the webhook. Send `join <your-code>` again before a demo.
5. The 24-hour window: WhatsApp allows free-form messages only within 24 hours of the owner's last message. The agent records the time of each owner message and stops sending free-form text at 23 hours 30 minutes. Outside that window it does not drop the message. It queues the message, shows it under "Queued owner messages" on `/monitor`, and sends the queue in order the next time the owner messages the agent. Queued text is cut to 1500 characters. Telegram has no such window.
6. Approvals on WhatsApp are numbered text replies: `<id> 1` approves, `<id> 2 <text>` edits, `<id> 3` rejects. Buttons are a Telegram feature only.

## First run: setup happens on the owner channel

Once the bot (or WhatsApp) works, the owner sets the business up from the phone. Nothing changes until the owner approves.

1. Send a photo of the price list. The agent replies with a draft: services and prices it read, plus questions where it is not sure.
2. Send a voice note with the opening hours.
3. Reply to the draft with the approval number: `<id> 1` to apply, `<id> 2 <text>` to correct, `<id> 3` to reject (on Telegram you can tap the buttons).
4. The next booking email uses the new prices.

Text messages also work for the same changes. Send `hi` for an introduction, `commands` for the list of commands, `pending` for waiting tasks, and `profile` to see the current services and hours. `pause` and `resume` stop and restart customer emails.

Fallback, if photo or voice setup fails: edit `config/business.yaml` and restart. Know the limit: after the first run, the setup fields (services, hours, buffer, appointment length, follow-up settings) are read from the database copy, so YAML edits to those fields are ignored until that copy is cleared. The simple reset is to stop the agent and delete the file at `SQLITE_PATH`. This also deletes the audit log and the message queue. Trust settings, autonomy rules and the email rate limit always come from the YAML and `.env`.

## Demo mode

Demo mode compresses the agent's clock so a three-day follow-up happens in minutes.

In `.env`:

```
DEMO_MODE=1
TICK_SECONDS=15
```

`DEMO_MODE=1` turns demo mode on at startup. The length of one simulated day comes from `demo_mode.minutes_per_day` in the config (the example uses 2, so one day is 2 minutes). The `/monitor` page shows a "Demo mode" line while it is on. If `DEMO_MODE` is unset, the config's `demo_mode.enabled` value applies.

## Documents

- `AGENT.md`: model, stack, the four-step pipeline, timers.
- `SAFETY.md`: each safety rule, the code and test that enforce it, and the known limits.
- `tests/traps/RESULTS.md`: the official Trap Pack results.
- `traces/`: real execution logs written by the agent (JSONL). An index file is still to be written.
- `.env.example`: every variable the code reads.

## License

MIT. See `LICENSE`.

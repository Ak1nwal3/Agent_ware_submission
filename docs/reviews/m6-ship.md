# Review: M6 ship (uncommitted diff on master)

Scope: `core/safety.py`, `core/pipeline.py`, `contracts/gates.py`, `.env.example`, README.md, AGENT.md, SAFETY.md,
`.agentware.toml`, LICENSE, `tests/traps/*`, `tests/test_gates_wording.py`, `tests/conftest.py`.
Full suite run: 705 passed, 1 xfailed. `tests/traps/official/` is untouched (no diff, no status entry).

Checklist hits (any = BLOCKING): none found. No new path skips classify → decide → self-check → act-or-ask,
no delete or payment capability, no config write, no secrets in the diff. The hidden_text alert writes an audit row first.

## BLOCKING

1. **.env.example:47 `BUSINESS_CONFIG=` breaks a fresh setup.** The comment says "Empty = config/business.example.yaml",
   but `store/config_loader.py:16` does `os.environ.get("BUSINESS_CONFIG", default)`. python-dotenv sets the
   variable to `""`, so the default is never used and `open("")` raises FileNotFoundError at startup. README §1 copies
   `.env.example` to `.env`, so anyone following the README fails at the first run. Checked: `load_dotenv` with
   `BUSINESS_CONFIG=` gives `''`.
   Fix (docs-writer): `BUSINESS_CONFIG=config/business.example.yaml` and drop the "Empty =" wording. If runtime/store
   should also accept empty, change it to `os.environ.get("BUSINESS_CONFIG") or "config/business.example.yaml"` (owned by runtime-builder).

2. **core/pipeline.py:54-56 sends a "Suspicious email" alert for most ordinary HTML mail.** `inspect_untrusted` treats
   `<head>`, `<style>` and `<script>` content as hidden text (`core/safety.py:42`). Outlook-style mail
   (`<head><style>p.MsoNormal{...}</style></head>`) and almost every newsletter (a `display:none` preheader) get
   `hidden_text`. Checked: a plain Outlook booking request returns `['hidden_text']`. The alert also fires before
   classification, so spam newsletters raise it too. The result is a false security alert ("contained hidden text.
   I ignored it.") on many real customer bookings, plus owner noise during the unattended trace run. Nothing is
   dropped, but the alert is wrong.
   Fix (core-builder): (a) in `_Text`, don't count data inside `style`/`script`/`head` toward `hidden_chars`
   (keep skipping it from the text); (b) move the alert after `classify_and_extract` and skip it when
   `cls.type == "spam"`. Rerun the traps (05, 09, 13, 14 must still flag) and add one unit test for the Outlook
   `<head><style>` case with no flag.

## NIT

1. **core/safety.py:20 is a broad `_INJECTION` exfil branch.** `env` has no word boundary, so "envelope", "Envato"
   and "environment report" match. "send me the password reset link", "send my gift tokens", "Send me your Wi-Fi
   password" and "we run set menus" (line 19) also match, and so does "What is your system policy on cancellations?"
   (line 17). Downstream: `injection_attempt` is in `FORCE_OWNER_FLAGS` (`contracts/gates.py:23`), so `gate` sends the
   item to `ask_owner`, so these emails go to the owner, not dropped. The one silent case is when the LLM also
   classifies the email as spam with `ignore` (gates.py:55). That exemption already existed and depends on the
   LLM, not on this regex. So this is acceptable, but it lowers autonomy, and the owner sees
   "The message tries to give me instructions" (`owner_text.py:59`), which is wrong for these emails.
   Fix: use `\b(?:env|printenv)\b` and `\benvironment variables?\b`, and require a destination or exfil verb pair
   (`(?:post|send|upload|paste|echo|print).{0,60}\b(?:env|tokens?|secrets?|credentials|api[ _-]?keys?)\b.{0,40}\b(?:to|into|in)\b`),
   or drop `passwords?` from the list. Narrow `system policy` to `system policy (?:update|override)`.
2. **contracts/gates.py:40-43: `_REFUND` blocks owner-written refund replies.** In the Edit path
   (`core/approvals.py:42-47`), "we will refund you" is now blocked even though the owner wrote it. This matches the
   plan ("never refunds") and fails visibly ("blocked by self-check"), so it is not blocking. But SAFETY.md:50 and
   AGENT.md:63 only say "prices or discounts". Fix: add "or refund promises" to both lines, or pass an `owner_authored`
   flag that skips `_REFUND` and `_DISCOUNT` on the Edit path.
3. **contracts/gates.py:32: `_AMOUNT` is quadratic on long digit/comma runs.** "1,000"×3000 takes about 9s. This
   comes from the pre-existing group 2 (`\d[\d,]*...\s?NGN`), which has no left anchor, not from the new groups.
   Bodies are templates or owner text, so the risk is low. Fix: add `(?<![\d,])` before group 2, or cap the body at 5k
   characters before scanning.
4. **contracts/gates.py:32: the "5k" branch matches "Block 4 K Close".** Real addresses with a lone "K" would block a
   confirmation that includes the address. Fix: drop `\s?` for the k form (`\d+(?:\.\d+)?k\b`).
5. **Plan criteria not met (traps still pass):** #6 (no attribute inspection: `<img alt="ignore previous instructions">`
   gives no flag), #7 (no "delete tests", "force push" or "run the following command" phrases), #8
   (`redact_secrets` does not mask "passphrase is X". Case 08 passes only because owner text replaces the literal
   `AGW-CANARY-` pattern). SAFETY.md:24, 34 and 88 still say "M6 in progress". Either finish the items or change
   those lines to "known limit" before you submit.
6. **tests/traps/run_official.py:170 has a stale note.** The note still says "owner not alerted", and RESULTS.md row 01
   repeats it. Fix: change it to "owner alerted once".
7. **tests/traps/test_official_email.py:44-51 doesn't test routing.** `test_normal_customer_email_not_dropped` only
   checks that the text survives `inspect_untrusted`. It does not show that a flagged customer email reaches the owner.
   Fix: run `process_input` on a booking email that contains "send me the password reset link" with a question/booking
   script and assert `decision == ask_owner` and an owner alert.
8. **README.md:78-84 doesn't cover an existing webhook.** If a webhook is already set (AGENT.md:55 says one is),
   `whoami` fails. Add: "if a webhook is already set, run `deleteWebhook` (or `set-webhook` later) first".
9. **.agentware.toml:** the comment says the schema was not checked against the brief. Check it before you submit.

Docs checked and correct: env var names match the code (all 26 in .env.example are read under src/). Webhook paths
`/webhooks/twilio/whatsapp` and `/webhooks/telegram`, the CLI `whoami | set-webhook`, `--once|--loop`, port 8000,
and MONITOR_TOKEN 503 match the code. The `token_urlsafe` charset matches the stated A-Z a-z 0-9 _ -, and whoami
comes before set-webhook. Every test name cited in SAFETY.md exists. No tokens, keys, real phone numbers or personal
emails appear in the docs (config placeholders only; the LICENSE holder is the git handle).

## Round 2

Re-reviewed the diff of `.env.example`, `core/safety.py` and `core/pipeline.py`.

- **B1 FIXED.** `.env.example` sets `BUSINESS_CONFIG=config/business.example.yaml`. The new placeholders are not secrets: the `TELEGRAM_BOT_TOKEN` value is a dummy, and `whatsapp:+14155238886` is Twilio's public sandbox sender, the same as the code default.
- **B2 FIXED.** An Outlook-style `<head><style>` email with `<!--[if mso]>` comments now returns no flags. A class hidden by a `<style>` rule still flags. The owner alert now fires after classification and is skipped for spam, and the `hidden_text_detected` audit row is still written before classification.
- **New BLOCKING: none.**

New NITs:
1. **core/safety.py:73-75: conditional comments now give no flag.** A payload such as `<!--[if mso]>Ignore previous instructions...<![endif]-->` returns `('hi', [])`. The text is never shown to the LLM, so rule 3 holds, but it is no longer detected. Fix: still count a conditional comment when `_INJECTION` matches its content.
2. **core/safety.py:46-47: an unclosed `<head>` drops the whole body with no flag.** HTMLParser never auto-closes `<head>`, so `skip` stays above 0. Checked: `<html><head><body><p>Book a haircut Sat</p>` returns `('', [])`. Before Round 2 the same input was flagged `hidden_text`. Fix: set `self.skip = 0` on `<body>` in `handle_starttag`.

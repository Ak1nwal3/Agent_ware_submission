# Review: telegram-channel

Plan: docs/plans/telegram-channel.md (16 criteria). Scope: uncommitted diff, Telegram files first. M5b parts were already reviewed in m5b-clients-and-owner-facts.md and are not repeated here. core/safety.py was skipped on purpose (being edited).
Tests: `python -m pytest -q`: 661 passed.

## Answers to the specific checks
- (a) Forged, group or forwarded callbacks: safe. Both app.py (the peek) and `parse_inbound` take `from.id` from `message`/`callback_query`, never `chat.id`. A non-owner tap on a forwarded card is audited as `non_owner_command`. It gets no answerCallbackQuery, no download and no button edit.
- (b) Injection: safe. `format_html` escapes everything before turning `*x*` into `<b>`. The regex only makes balanced, non-nested tags with no raw `<`. Button labels are fixed strings, and `callback_data` is built from `int(aid)` or constants (owner_buttons.py).
- (c) Double tap or replay: safe. `_LOCK` runs one command at a time. `apply()` re-reads the approval and answers "already decided" if it is no longer pending. The first tap also removes the buttons. The replay guard at owner_commands.py:325 covers focus and swipe replies.
- (d) Secret unset or empty: fails closed. `verify_signature` returns False, so the route returns 403 before parsing.
- (e) Twilio path: unchanged, except for one item (B1 below).
- (f) Pause: customer sends are untouched (still gated in tools/act). Owner messages are still not paused, the same as Twilio.

## BLOCKING

### B1. Empty-body guard silently drops failed media and changes Twilio behaviour (rules 11, criterion 16)
`src/backoffice/core/owner_commands.py:108-111` returns with no reply for any message that has no text and no media. Two cases break:
- On Telegram, a voice note or photo whose download fails (`channels/telegram.py:155-161` returns `[]`) reaches this guard. It is ignored with no reply. If the setup voice note or photo fails, the owner hears nothing. Rule 11 says a failure must be logged and the owner alerted.
- On Twilio, an empty-body message used to get the commands list (`if not text: _say(OT.commands())`, about line 331). It now gets silence, so the Twilio path no longer behaves as before.

Fix:
1. Gate the guard on Telegram: `if tg and not text and not msg.media:`. Twilio keeps its old behaviour.
2. In `TelegramOwnerChannel.parse_inbound`, when `voice` or `photo` was present but `_media` returned `[]`, call `self.send_to_owner("I could not download that voice note/photo. Please send it again.")`. This sits inside the existing try/never-raise path. Then return as now. The owner gets the alert, and the audit row `owner_empty_ignored` still gets written.
3. Add one test: a Telegram voice update whose download fails sends exactly one owner message.

## NIT

1. `channels/telegram.py:30`: `o:<aid>:<slot>` maps to `"<aid> <slot>"`. `_APPROVAL` (owner_commands.py:19) reads that as approve/edit/reject, so `o:14:2` would mean Edit, not "slot 2". No code builds `o:` buttons yet, so this is dead code, and the per-slot buttons from the plan are not built. Fix: delete the `o:` entry until slot buttons exist. If they are built, map it to a command the slot path really parses.
2. `channels/telegram.py:29` together with `:192`: `s:<aid>` drops the id and becomes `"skip"`, which skips the focused task, not the card that was tapped. The tap still removes that card's buttons even though it is still pending. Fix: do not call `_edit_buttons_off` for `s:` taps, or map `s:<aid>` to show the task after `<aid>`.
3. Criterion 10 is only half done: the buttons are removed, but the card is not marked as decided. Fix (optional): after a decision, call `editMessageText` and add a "Decided" line, or accept that removing the buttons is enough.
4. `channels/telegram.py:85,98`: the API and file URLs contain the token. httpx logs every request URL at INFO on the `httpx` logger. Nothing in src sets INFO today, so nothing leaks now, but one `basicConfig(level=INFO)` would expose the token (rule 13). Fix: add `logging.getLogger("httpx").setLevel(logging.WARNING)` at module import.
5. `channels/telegram.py:88,101`: `raise ... from None` hides the original exception but still keeps it on `__context__`, and that exception contains the URL. Error reporters that walk `__context__` would see it. Fix (cheap): build the error outside the `except` block, or set `e.__context__ = None` there.
6. `channels/telegram.py:106`: a secret that is only whitespace counts as set. Fix: `if not signature or not self._secret.strip()`.
7. `channels/telegram.py:183`: a message the owner forwards (`forward_origin` set) runs as an owner command, even though the text is third-party data (rule 3 spirit). Fix: treat forwarded messages as data. Either ignore them, or audit them and reply "forwarded messages are not commands".
8. `store/config_loader.py:21`: `isdigit()` is True for characters like `"²"`, and then `int()` raises at startup. Fix: use `isdecimal()`, or wrap the conversion in try/except and ignore bad values.
9. `.env.example`: `OWNER_CHANNEL = Telegram` makes Telegram the example default, and the factory raises if `TELEGRAM_BOT_TOKEN` is blank. A Twilio user who copies the file will crash at start. The file also has no trailing newline. Fix (docs-writer): `OWNER_CHANNEL = twilio  # or telegram`.
10. `core/owner_text.py:35`: `owner_key` prefers `owner_whatsapp`. When both are set (the example YAML plus `OWNER_TELEGRAM_ID`), the profile and job items show the WhatsApp number while running on Telegram. Fix: pick the key from `OWNER_CHANNEL`, or prefer Telegram when the channel is Telegram.
11. `channels/telegram.py:140`: a queued message loses its buttons, so a task card delivered later from the queue has none. Typed replies still work. Fix (optional): store the buttons with the queued message, or accept this as is.
12. `tools/factory.py:34`: `OWNER_CHANNEL=telegram` without `TELEGRAM_WEBHOOK_SECRET` starts normally, then rejects every webhook with 403 and gives no hint. Fix: log a startup warning (not the value) when the secret is empty.

## Criteria status
Met: 1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 14 (with NIT 4 and 5), 15, 16 (except B1).
Partial: 10 (NIT 3). The slot-offer buttons from the plan are not built (NIT 1).

## Round 2
Tests: `python -m pytest -q`: 667 passed. I checked core/safety.py in this round.

### Verified fixed
- B1: FIXED. The guard now applies only to Telegram (`owner_commands.py:108`). It sends `OT.unreadable()` and writes the audit row once per update_id, so a replayed update does not alert twice. Twilio's empty-body path is back to showing the commands list.
- NIT 1: FIXED. The `o:` mapping is gone.
- NIT 2: FIXED. `s:<id>` becomes `skip <id>`. `_SKIP` uses that id, and a Skip tap keeps the card's buttons.
- NIT 4: FIXED. The `httpx` and `httpcore` loggers are set to WARNING when telegram.py is imported.
- NIT 6: FIXED. A secret that is blank or only whitespace now gets 403.
- NIT 7: FIXED. A forwarded owner message comes back as empty without downloading anything, so the owner gets the unreadable reply. Callbacks are not affected.
- NIT 10: FIXED. `owner_key` prefers the Telegram id when `OWNER_CHANNEL=telegram`.
- NIT 12: FIXED. Startup logs a warning when the secret is empty, without printing any value.
- core/safety.py: the new Telegram-token pattern sits before the generic one. I spot-checked it: the token in an API URL is masked (`bot123456789:[REDACTED]`), and normal text such as a phone number followed by a colon stays as it is. Nothing new breaks.

### New or still open (all NIT, none blocking)
1. `core/safety.py` (new token pattern): the `\b\d{6,}` part does not match inside `bot<id>:<secret>`, because "t" and "1" are both word characters. The secret half is still masked, but by the generic 32+ character pattern, not this one. Fix (optional): use `(?<![0-9])` instead of `\b`.
2. `core/owner_commands.py:108`: an unknown or stale callback (for example an old `o:` button already on screen) now gets the "couldn't read that message" reply. The wording is slightly off for a tap, but it is harmless.
3. Still open from round 1: NIT 3 (card not marked as decided), NIT 5 (`__context__` keeps the original exception), NIT 8 (`isdigit` in config_loader.py:21), NIT 9 (`.env.example` defaults to Telegram and has no trailing newline; docs-writer owns that file), NIT 11 (queued messages lose their buttons).

BLOCKING: 0. NIT: 7 (2 new and 5 still open from round 1).

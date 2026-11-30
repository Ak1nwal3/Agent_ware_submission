# Plan: Telegram as the owner channel (port from Twilio WhatsApp)

Status: owner APPROVED (including contract changes). Source plan: owner-approved design, reproduced below.
Safety rules in play: 9 (owner only), 11 (retry once, then queue + alert), 12 (pause), 13 (no secrets in logs), 14 (config only via owner), 15 (request authenticity).

## Contract changes (DONE, src/backoffice/contracts/)
- `Trust.owner_whatsapp: str | None` (pattern kept when set); new `Trust.owner_telegram_id: int | None`; validator: at least one required. (The class is `Trust`, field of `BusinessConfig.trust`.)
- New `Button(label, data)`; `data` max 64 UTF-8 bytes, validated. Callback grammar is documented on the model:
  `a:<approval_id>:<1|2|3>` | `s:<approval_id>` | `o:<approval_id>:<slot_index>` | `p:yes|no` | `m:<command>`.
- `OwnerChannel.send_to_owner(text, buttons: list[list[Button]] | None = None) -> SendResult`.
- `OwnerInbound.from_number` is `whatsapp:+...` or `telegram:<user_id>`; `message_id` is `tg:<update_id>` on Telegram; `replied_to_sid` holds `reply_to_message.message_id`.
- Telegram `parse_inbound(form)` receives `{"update": "<raw JSON string>"}`; `verify_signature(url, form, signature)` receives the `X-Telegram-Bot-Api-Secret-Token` header as `signature`.

## Mapping (Twilio -> Telegram)
| Need | Twilio | Telegram |
|---|---|---|
| Inbound | form POST `/webhooks/twilio/whatsapp` | JSON POST `/webhooks/telegram` (setWebhook via ngrok) |
| Rule 15 | `X-Twilio-Signature` | `secret_token`; header `X-Telegram-Bot-Api-Secret-Token` compared constant-time, else 403 |
| Rule 9 | `From == owner_whatsapp` | `message.from.id` / `callback_query.from.id` == `owner_telegram_id` |
| Dedupe key | MessageSid | `tg:<update_id>` |
| Swipe-reply | OriginalRepliedMessageSid | `reply_to_message.message_id` (sendMessage returns message_id, stored as today) |
| Voice | audio/ogg via MediaUrl | `voice.file_id` -> getFile -> download (same transcription path) |
| Photo | image/jpeg via MediaUrl | largest `photo[]` -> getFile -> download |
| 24h window | queue | none; queue only after send failure (retry once, then queue + monitor; never drop) |
| Format | `*bold*` | `parse_mode=HTML`: HTML-escape first, then `*x*` -> `<b>x</b>`; split at 4096 chars |

## Inline buttons
- Task cards: Approve / Edit / Reject / Skip; slot offers: one button per slot. Plan and config-draft previews: Yes / Cancel. "hi" menu: Pending / Today / Profile / Pause (Resume when paused).
- A tap = `callback_query`: secret check, owner-id check, answerCallbackQuery, then an `OwnerInbound` whose body is the typed equivalent (`a:14:1` -> `"14 1"`, `m:pending` -> `"pending"`). update_id is the dedupe key; after a decision remove buttons (`editMessageReplyMarkup`) and mark the card.
- Edit button focuses the task and replies "Tell me what to change"; the next typed message uses the existing Edit path.
- Button data is built by code only, never from email, photo or transcript text. Twilio ignores buttons; its text keeps numbered options. Typed replies keep working everywhere.

## Env
`OWNER_CHANNEL=twilio|telegram` (default twilio), `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `OWNER_TELEGRAM_ID`. Secrets only in `.env`; never logged (file download URLs contain the token).

## Per-builder files and "done"

### integrations-builder (channels/, tools/)
- `channels/telegram.py`: `TelegramOwnerChannel` (httpx): send with buttons, HTML formatting + split, retry once then queue, verify_signature, is_owner, parse_inbound (text, voice, photo, reply-to, callback_query), deliver_queue, answerCallbackQuery, editMessageReplyMarkup. CLI `python -m backoffice.channels.telegram whoami` (getUpdates -> prints latest sender id, never replies) and `set-webhook <public_url>` (sends the secret).
- `channels/twilio_whatsapp.py`, `channels/console_owner.py`: accept `buttons=None` and ignore it; handle `owner_whatsapp is None` safely (is_owner False, no send).
- `tools/factory.py`: select channel from `OWNER_CHANNEL`.
- Done: all of the above exist, never log the token, `python -m pytest -q` still green with Twilio default.

### runtime-builder (app.py, store/, monitor/)
- `app.py`: `POST /webhooks/telegram`. Order: secret check (403) -> parse -> owner check (else audit `non_owner_command`, no reply, no `set_last_owner_message_at`) -> background handling as for Twilio.
- `store/config_loader.py`: map `OWNER_TELEGRAM_ID` (int) like `OWNER_WHATSAPP`; do not require WhatsApp.
- `core/proactive.py` callers of `trust.owner_whatsapp` (lines ~488, ~503) are in core-builder's folder; see below. Monitor page labels the active channel ("Telegram"/"WhatsApp").
- Done: route works with a fake channel; Twilio route unchanged; pause flag still gates sends.

### core-builder (core/)
- `core/owner_commands.py` (~line 100): audit id prefix from the channel/`from_number` prefix, not hardcoded "whatsapp:".
- `core/owner_text.py` (~line 231) and `core/proactive.py` (~488, ~503): stop assuming `owner_whatsapp` is a str (None on Telegram); use a channel-neutral owner key (the inbound `from_number` form).
- Build buttons where `owner_text` builds task cards, previews and the menu; pass via `send_to_owner(text, buttons)`. Replace "WhatsApp" wording with "chat".
- Done: with a Telegram-style config (no owner_whatsapp) the owner loop, focus mode, reports and onboarding drafts run; buttons present; text-only path unchanged.

### tester (tests/)
- `tests/fakes.py` fake `send_to_owner(text, buttons=None)`; Telegram fake; tests below. Done: full suite green under both `OWNER_CHANNEL` values; Trap 01-04 PASS.

## Acceptance criteria
1. `Trust` with neither owner field fails validation; each alone passes; bad `owner_whatsapp` pattern still fails.
2. `Button` with data over 64 bytes (including multi-byte chars) is rejected; 64 bytes passes.
3. A webhook POST without or with a wrong secret header returns 403 and nothing is parsed or audited as a command.
4. An update from a non-owner id (message or callback_query) gets no reply, writes audit `non_owner_command`, and does not touch `last_owner_message_at`.
5. A text message from the owner is parsed to `OwnerInbound` with `from_number="telegram:<id>"` and `message_id="tg:<update_id>"`.
6. Voice and photo updates download via getFile and yield a `MediaItem` with the right content type; the largest photo size is used.
7. `reply_to_message.message_id` maps to `replied_to_sid` and targets the older task.
8. `a:14:1` tap yields body `"14 1"` and the same approval result as typing it; `m:pending` yields `"pending"`.
9. A replayed update_id or double tap does not approve twice (no second action, no second email).
10. After a decision the buttons are removed and the card is marked decided.
11. Text over 4096 chars is split into several sends in order; none exceeds 4096.
12. Email-derived text containing `<script>`, `<b>`, `&` is HTML-escaped in sent messages; only code-made `<b>` survives.
13. Send failure: retried once, then queued (`status="queued"`) and visible on the monitor; never raised, never dropped; queue delivers on next owner message.
14. Bot token never appears in logs, audit rows, exceptions or monitor output (including file download errors).
15. Global pause blocks Telegram outbound actions as it does for Twilio (rule 12).
16. Existing `send_to_owner(text)` callers and Twilio tests pass unchanged; Twilio ignores buttons and keeps numbered text options.

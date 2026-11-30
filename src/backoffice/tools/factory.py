from __future__ import annotations

import logging
import os

from ..channels.console_owner import ConsoleOwnerChannel
from ..channels.telegram import TelegramOwnerChannel
from ..channels.twilio_whatsapp import TwilioOwnerChannel
from .calendar import GoogleCalendarClient
from .docs import GoogleDocsClient
from .gmail import GmailClient
from .pause_guard import GuardedCalendar, GuardedDocs, GuardedMail, GuardedSheets
from .sheets import GoogleSheetsClient, NullSheets


def build_tools(cfg, store, clock):
    return (GuardedMail(GmailClient(), store, cfg, clock),
            # live config: an onboarding apply can change hours/buffer after start-up (rule 14)
            GuardedCalendar(GoogleCalendarClient(cfg, cfg_provider=lambda: store.get_config() or cfg),
                            store),
            GuardedSheets(NullSheets(), store))


def build_docs(cfg, store, clock):
    """Doc ids (NOTES_DOC_ID / RESEARCH_DOC_ID env, else kv + create-on-first-use) are resolved by core."""
    return GuardedDocs(GoogleDocsClient(), store)


def build_sheets(cfg, store, clock):
    """Real Sheets; app.py calls this only when the saved token already has the Sheets scope."""
    return GuardedSheets(GoogleSheetsClient(store=store), store)


def build_owner_channel(cfg, store, clock):
    if os.environ.get("OWNER_CHANNEL", "twilio").strip().lower() == "telegram":
        if not os.environ.get("TELEGRAM_BOT_TOKEN"):
            raise RuntimeError("OWNER_CHANNEL=telegram needs TELEGRAM_BOT_TOKEN")
        if not os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip():
            logging.getLogger("backoffice.telegram").warning("TELEGRAM_WEBHOOK_SECRET is empty: every webhook will get 403")
        return TelegramOwnerChannel.from_env(cfg, store, clock)
    if os.environ.get("TWILIO_ACCOUNT_SID") and os.environ.get("TWILIO_AUTH_TOKEN"):
        return TwilioOwnerChannel.from_env(cfg, store, clock)
    return ConsoleOwnerChannel(cfg)

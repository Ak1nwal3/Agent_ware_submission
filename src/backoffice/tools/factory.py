from __future__ import annotations

import logging
import os
import threading

from ..channels.console_owner import ConsoleOwnerChannel
from ..channels.telegram import TelegramOwnerChannel
from ..channels.twilio_whatsapp import TwilioOwnerChannel
from . import google_auth
from .calendar import GoogleCalendarClient
from .docs import GoogleDocsClient
from .gmail import GmailClient
from .pause_guard import GuardedCalendar, GuardedDocs, GuardedMail, GuardedSheets, OfflineClient
from .sheets import GoogleSheetsClient, NullSheets


def make_gmail():
    return GmailClient()


def make_calendar(cfg, store):
    # live config: an onboarding apply can change hours/buffer after start-up (rule 14)
    return GoogleCalendarClient(cfg, cfg_provider=lambda: store.get_config() or cfg)


def make_sheets(store):
    return GoogleSheetsClient(store=store)


def make_docs():
    return GoogleDocsClient()


def _base_connected() -> bool:
    """True only when a saved token already holds the base Gmail + Calendar scopes."""
    try:
        token_file = os.getenv("GOOGLE_TOKEN_FILE")
        if not token_file or not os.path.exists(token_file):
            return False
        return set(google_auth.BASE_SCOPES) <= google_auth._saved_scopes(token_file)
    except Exception:
        return False


def _make_or_offline(make, store=None):
    """Real client, built without ever opening a consent flow; OfflineClient when not possible."""
    if not _base_connected():
        return OfflineClient()
    try:
        with google_auth.no_consent():
            return make()
    except Exception as exc:
        logging.getLogger(__name__).warning("google startup client failed: %s", type(exc).__name__)
        try:  # token is valid but the client is offline: tell Integrations a restart is needed
            if store is not None:
                store.kv_set("google_restart_needed", "1")
        except Exception:
            pass
        return OfflineClient()


def build_tools(cfg, store, clock):
    """Never opens a browser consent: with no (or a partial) token the guards wrap OfflineClient and
    rebuild_google swaps the real clients in after a connect."""
    return (GuardedMail(_make_or_offline(make_gmail, store), store, cfg, clock),
            GuardedCalendar(_make_or_offline(lambda: make_calendar(cfg, store), store), store),
            GuardedSheets(NullSheets(), store))


def build_docs(cfg, store, clock):
    """Doc ids (NOTES_DOC_ID / RESEARCH_DOC_ID env, else kv + create-on-first-use) are resolved by core."""
    with google_auth.no_consent():
        return GuardedDocs(make_docs(), store)


def build_sheets(cfg, store, clock):
    """Real Sheets; app.py calls this only when the saved token already has the Sheets scope."""
    with google_auth.no_consent():
        return GuardedSheets(make_sheets(store), store)


_rebuild_lock = threading.Lock()
_log = logging.getLogger(__name__)


def _offline(tools) -> None:
    for name in ("gmail", "calendar", "sheets", "docs"):
        g = getattr(tools, name, None)
        if g is not None and hasattr(g, "mark_offline"):
            g.mark_offline()


def rebuild_google(tools) -> dict:
    """Rebuild the Google clients in place inside the existing guard objects. Never raises, never opens consent.

    Returns {"connected": bool, "account": str, "failed": [service names]}.
    """
    with _rebuild_lock:
        try:
            if not google_auth.is_connected():
                _offline(tools)
                return {"connected": False, "account": "", "failed": []}
            store, cfg = tools.store, tools.config
            failed: list[str] = []
            account = ""
            with google_auth.no_consent():
                def swap(name, make):
                    g = getattr(tools, name, None)
                    try:
                        real = make()
                    except Exception as exc:
                        _log.warning("google rebuild %s failed: %s", name, type(exc).__name__)
                        if g is not None and hasattr(g, "mark_offline"):
                            g.mark_offline()
                        failed.append(name)
                        return None
                    if g is not None and hasattr(g, "swap_inner"):
                        g.swap_inner(real)
                    return real

                gm = swap("gmail", make_gmail)
                swap("calendar", lambda: make_calendar(cfg, store))
                swap("sheets", lambda: make_sheets(store))
                if getattr(tools, "docs", None) is None:
                    try:
                        tools.docs = GuardedDocs(make_docs(), store)
                    except Exception as exc:
                        _log.warning("google rebuild docs failed: %s", type(exc).__name__)
                        failed.append("docs")
                else:
                    swap("docs", make_docs)
            if gm is not None:
                try:
                    account = (gm.account_address() or "").lower()
                except Exception:
                    account = ""
            return {"connected": True, "account": account, "failed": failed}
        except Exception as exc:  # never raise
            _log.warning("google rebuild failed: %s", type(exc).__name__)
            try:
                _offline(tools)
            except Exception:
                pass
            return {"connected": False, "account": "", "failed": ["gmail", "calendar", "sheets", "docs"]}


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

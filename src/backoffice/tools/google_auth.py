"""Google OAuth. Paths come from env vars; token contents are never printed or logged."""
from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from typing import Callable

from dotenv import load_dotenv


load_dotenv(dotenv_path='.env')

BASE_SCOPES = ["https://www.googleapis.com/auth/gmail.modify", "https://www.googleapis.com/auth/calendar"]
DOCS_SCOPE = "https://www.googleapis.com/auth/documents"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
SCOPES = BASE_SCOPES + [DOCS_SCOPE, SHEETS_SCOPE]  # full list for the consent script only


def _saved_scopes(token_file: str) -> set[str]:
    # Only the scope list is read from the token file; nothing from it is printed or logged.
    import json
    try:
        with open(token_file, encoding="utf-8") as f:
            return set(json.load(f).get("scopes") or [])
    except Exception:
        return set()


API_TIMEOUT_SECONDS = 45  # per HTTP request; a hang raises (socket timeout) into the retry-once-then-alert path


def build_service(name: str, version: str, creds):
    """Google API client whose HTTP calls time out instead of hanging forever."""
    import google_auth_httplib2
    import httplib2
    from googleapiclient.discovery import build
    http = google_auth_httplib2.AuthorizedHttp(creds, http=httplib2.Http(timeout=API_TIMEOUT_SECONDS))
    return build(name, version, http=http, cache_discovery=False)


PROMPT_RECONNECT = "consent"
PROMPT_CHANGE = "select_account consent"


class ConsentNeeded(RuntimeError):
    """Raised instead of opening a browser consent while `no_consent()` is active."""


_tl = threading.local()


@contextmanager
def no_consent():
    """Inside this block get_credentials never opens a consent flow (used by factory.rebuild_google)."""
    prev = getattr(_tl, "no_consent", False)
    _tl.no_consent = True
    try:
        yield
    finally:
        _tl.no_consent = prev


def get_credentials(scopes: list[str] | None = None, timeout_seconds: int | None = None,
                    prompt: str | None = None):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    scopes = scopes or SCOPES
    token_file = os.getenv("GOOGLE_TOKEN_FILE")
    creds = None
    if prompt is not None:  # forced consent: the saved token is ignored (not read, not deleted)
        if getattr(_tl, "no_consent", False):
            raise ConsentNeeded("consent needed")
        flow = InstalledAppFlow.from_client_secrets_file(os.getenv("GOOGLE_CREDENTIALS_FILE"), scopes)
        kwargs = {} if timeout_seconds is None else {"timeout_seconds": timeout_seconds}
        creds = flow.run_local_server(port=0, prompt=prompt, **kwargs)
        if not set(SCOPES) <= set(getattr(creds, "scopes", None) or []):
            raise ValueError("partial")  # nothing written; an existing token stays untouched
        os.makedirs(os.path.dirname(token_file) or ".", exist_ok=True)
        with open(token_file, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
        return creds
    saved = _saved_scopes(token_file) if token_file and os.path.exists(token_file) else set()
    if set(scopes) <= saved:  # superset OK; missing requested scope -> re-consent
        # load with the saved scopes so a refresh rewrite never drops scopes (e.g. Docs) from the token
        creds = Credentials.from_authorized_user_file(token_file, sorted(saved))
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    else:
        if getattr(_tl, "no_consent", False):
            raise ConsentNeeded("consent needed")
        flow = InstalledAppFlow.from_client_secrets_file(os.getenv("GOOGLE_CREDENTIALS_FILE"), scopes)
        kwargs = {} if timeout_seconds is None else {"timeout_seconds": timeout_seconds}
        creds = flow.run_local_server(port=0, **kwargs)
    os.makedirs(os.path.dirname(token_file) or ".", exist_ok=True)
    with open(token_file, "w", encoding="utf-8") as f:
        f.write(creds.to_json())
    return creds


# --- local "Connect Google" helpers (fixed messages only; no paths, tokens or exception text) ---
_log = logging.getLogger(__name__)
_lock = threading.Lock()
_state: dict = {"state": "idle", "message": ""}
_CONNECT_TIMEOUT_SECONDS = 300
_MSG_NO_CREDS = "Google credentials file not found. Save it as secrets/credentials.json and set GOOGLE_CREDENTIALS_FILE."
_MSG_NO_TOKEN_VAR = "GOOGLE_TOKEN_FILE is not set. Set it in the .env file and restart the agent."
_MSG_PARTIAL = "Not all access was allowed. Allow all four on the Google screen and try again."
_MSG_FAILED = "Google consent did not finish. Try again."
_MSG_NOT_REMOVED = "Could not remove the saved Google sign-in. Delete the token file by hand and try again."
_MSG_WAIT_CHOOSE = "Waiting for you to choose an account on Google's screen."
_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
_on_connected: Callable[[str], None] | None = None


def set_on_connected(fn: Callable[[str], None] | None) -> None:
    """Hook called as fn(kind) in the consent thread after a successful consent, before state flips to connected."""
    global _on_connected
    _on_connected = fn


def is_connected() -> bool:
    try:
        token_file = os.getenv("GOOGLE_TOKEN_FILE")
        if not token_file:
            return False
        return set(SCOPES) <= _saved_scopes(token_file)
    except Exception:
        return False


def _snapshot_locked() -> dict:
    if _state["state"] == "running":
        return {"state": "running", "message": _state["message"]}
    if is_connected():
        return {"state": "connected", "message": "Google is connected."}
    if _state["state"] == "error":
        return {"state": "error", "message": _state["message"]}
    return {"state": "idle", "message": ""}


def connect_status() -> dict:
    with _lock:
        return _snapshot_locked()


def _set_locked(state: str, message: str = "") -> None:
    _state["state"] = state
    _state["message"] = message


def _run_connect(prompt: str | None = None, kind: str = "connect") -> None:
    try:
        if prompt is None:
            get_credentials(timeout_seconds=_CONNECT_TIMEOUT_SECONDS)
        else:
            get_credentials(timeout_seconds=_CONNECT_TIMEOUT_SECONDS, prompt=prompt)
        ok = is_connected()
        hook = _on_connected
        if ok and hook is not None:
            with _lock:
                _set_locked("running", "Finishing setup.")
            try:
                hook(kind)
            except Exception as exc:
                _log.warning("google connect hook failed: %s", type(exc).__name__)
        with _lock:
            if ok:
                _set_locked("connected", "Google is connected.")
            else:
                _set_locked("error", _MSG_PARTIAL)
    except ValueError as exc:
        _log.warning("google connect failed: %s", type(exc).__name__)
        with _lock:
            _set_locked("error", _MSG_PARTIAL if str(exc) == "partial" else _MSG_FAILED)
    except BaseException as exc:  # never let the thread die silently or leak text
        _log.warning("google connect failed: %s", type(exc).__name__)
        with _lock:
            _set_locked("error", _MSG_FAILED)


def connect_in_background() -> dict:
    with _lock:
        if _state["state"] == "running":
            return _snapshot_locked()
        if _signin["state"] == "pending":
            return {"state": "error", "message": _MSG_BUSY}
        if is_connected():
            _set_locked("connected", "Google is connected.")
            return _snapshot_locked()
        creds_file = os.getenv("GOOGLE_CREDENTIALS_FILE")
        if not creds_file or not os.path.isfile(creds_file):
            _set_locked("error", _MSG_NO_CREDS)
            return _snapshot_locked()
        if not os.getenv("GOOGLE_TOKEN_FILE"):
            _set_locked("error", _MSG_NO_TOKEN_VAR)
            return _snapshot_locked()
        _set_locked("running", "Waiting for you to allow access on the Google screen.")
        try:
            threading.Thread(target=_run_connect, name="google-connect", daemon=True).start()
        except Exception as exc:
            _log.warning("google connect thread failed: %s", type(exc).__name__)
            _set_locked("error", _MSG_FAILED)
        return _snapshot_locked()


def _precheck_locked() -> bool:
    """Credentials file and token variable present; sets the error state and returns False otherwise."""
    creds_file = os.getenv("GOOGLE_CREDENTIALS_FILE")
    if not creds_file or not os.path.isfile(creds_file):
        _set_locked("error", _MSG_NO_CREDS)
        return False
    if not os.getenv("GOOGLE_TOKEN_FILE"):
        _set_locked("error", _MSG_NO_TOKEN_VAR)
        return False
    return True


def _start_thread_locked(prompt: str, kind: str, message: str) -> None:
    _set_locked("running", message)
    try:
        threading.Thread(target=_run_connect, kwargs={"prompt": prompt, "kind": kind},
                         name="google-connect", daemon=True).start()
    except Exception as exc:
        _log.warning("google connect thread failed: %s", type(exc).__name__)
        _set_locked("error", _MSG_FAILED)


def reconnect_in_background() -> dict:
    """Forced re-consent (prompt=consent). Keeps the old token until a four-scope grant replaces it."""
    with _lock:
        if _state["state"] == "running":
            return _snapshot_locked()
        if _signin["state"] == "pending":
            return {"state": "error", "message": _MSG_BUSY}
        if not _precheck_locked():
            return _snapshot_locked()
        _start_thread_locked(PROMPT_RECONNECT, "reconnect", "Waiting for you to allow access on the Google screen.")
        return _snapshot_locked()


def _post_revoke(token: str) -> int | None:
    """The only place that does the revoke HTTP call. Token goes in the body only. None on any failure."""
    try:
        import requests
        r = requests.post(_REVOKE_URL, data={"token": token},
                          headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=10)
        return r.status_code
    except Exception:
        return None


def _revoke_and_delete() -> tuple[bool, bool]:
    """Returns (revoked, removed). Reads only the token value, sends it to Google, deletes the file."""
    import json
    token_file = os.getenv("GOOGLE_TOKEN_FILE")
    revoked = False
    if not token_file:
        return False, False
    token = None
    try:
        with open(token_file, encoding="utf-8") as f:
            data = json.load(f)
        token = data.get("refresh_token") or data.get("token") or None
        del data
    except Exception:
        token = None
    if token:
        try:
            status = _post_revoke(token)
        except Exception:
            status = None
        revoked = status == 200
        _log.info("google revoke: status %s", status)
    del token
    if not os.path.exists(token_file):
        return revoked, True
    try:
        os.remove(token_file)
        return revoked, True
    except Exception:
        pass
    try:
        with open(token_file, "w", encoding="utf-8") as f:
            f.write("{}")
        return revoked, True
    except Exception:
        return revoked, False


def _go_offline() -> None:
    try:
        from .pause_guard import mark_all_offline
        mark_all_offline()
    except Exception as exc:
        _log.warning("google offline failed: %s", type(exc).__name__)


def change_account_in_background() -> dict:
    """Revoke + delete the saved token, then a consent with the account chooser."""
    with _lock:
        if _state["state"] == "running":
            return _snapshot_locked()
        if _signin["state"] == "pending":
            return {"state": "error", "message": _MSG_BUSY}
        if not _precheck_locked():
            return _snapshot_locked()
        _set_locked("running", "Removing the old Google sign-in.")
    revoked, removed = _revoke_and_delete()
    with _lock:
        if not removed:
            _set_locked("error", _MSG_NOT_REMOVED)
            return {"state": "error", "message": _MSG_NOT_REMOVED, "revoked": revoked}
        _go_offline()  # guards offline first, then the consent starts (plan criterion 16)
        _start_thread_locked(PROMPT_CHANGE, "change", _MSG_WAIT_CHOOSE)
        return {**_snapshot_locked(), "revoked": revoked}


def disconnect() -> dict:
    """Revoke at Google and delete the local token. On failure to delete: state error, removed False."""
    with _lock:
        if _state["state"] == "running":
            return {"state": "running", "revoked": False}
        if _signin["state"] == "pending":
            return {"state": "error", "revoked": False, "message": _MSG_BUSY}
    revoked, removed = _revoke_and_delete()
    if not removed:
        return {"state": "error", "revoked": revoked, "message": _MSG_NOT_REMOVED}
    with _lock:
        _set_locked("idle", "")
    return {"state": "disconnected", "revoked": revoked}


# --- "Sign in with Google" (owner check by Gmail account email). Fixed messages only. ---
PROMPT_SIGNIN = "select_account"
_MSG_WRONG = "This Google account is not the owner of this agent. Sign in with the owner account."
_MSG_CANCELLED = "Sign-in was cancelled or timed out. Try again."
_MSG_BUSY = "Another Google flow is running. Finish it and try again."
_MSG_PENDING = "Waiting for you to choose an account on Google's screen."
_signin: dict = {"state": "idle", "email": "", "message": ""}


def _signin_set(state: str, email: str = "", message: str = "") -> None:
    with _lock:
        _signin.update(state=state, email=email, message=message)


def signin_status() -> dict:
    with _lock:
        return dict(_signin)


def signin_reset() -> None:
    with _lock:
        _signin.update(state="idle", email="", message="")


def _run_signin(owner_email: str | None) -> None:
    from google_auth_oauthlib.flow import InstalledAppFlow
    try:
        try:
            flow = InstalledAppFlow.from_client_secrets_file(os.getenv("GOOGLE_CREDENTIALS_FILE"), SCOPES)
            creds = flow.run_local_server(port=0, prompt=PROMPT_SIGNIN, timeout_seconds=_CONNECT_TIMEOUT_SECONDS)
        except Exception as exc:  # closed/denied consent screen or timeout
            _log.warning("google signin consent ended: %s", type(exc).__name__)
            _signin_set("cancelled", message=_MSG_CANCELLED)
            return
        if not set(SCOPES) <= set(getattr(creds, "scopes", None) or []):
            _signin_set("partial", message=_MSG_PARTIAL)
            return
        svc = build_service("gmail", "v1", creds)
        email = str(svc.users().getProfile(userId="me").execute().get("emailAddress") or "").strip().lower()
        if not email:
            raise ValueError("no email")
        if owner_email and email != owner_email.strip().lower():
            tok = getattr(creds, "refresh_token", None) or getattr(creds, "token", None)
            if tok:
                _post_revoke(tok)
            _signin_set("wrong_account", message=_MSG_WRONG)  # nothing written, old token untouched
            return
        token_file = os.getenv("GOOGLE_TOKEN_FILE")
        os.makedirs(os.path.dirname(token_file) or ".", exist_ok=True)
        with open(token_file, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
        hook = _on_connected
        if hook is not None:
            try:
                hook("signin")
            except Exception as exc:
                _log.warning("google signin hook failed: %s", type(exc).__name__)
        _signin_set("signed_in", email=email, message="Signed in.")
    except BaseException as exc:
        _log.warning("google signin failed: %s", type(exc).__name__)
        _signin_set("error", message=_MSG_FAILED)


def signin_in_background(owner_email: str | None) -> dict:
    with _lock:
        if _signin["state"] == "pending":
            return dict(_signin)
        if _state["state"] == "running":
            _signin.update(state="error", email="", message=_MSG_BUSY)
            return dict(_signin)
        creds_file = os.getenv("GOOGLE_CREDENTIALS_FILE")
        if not creds_file or not os.path.isfile(creds_file):
            _signin.update(state="error", email="", message=_MSG_NO_CREDS)
        elif not os.getenv("GOOGLE_TOKEN_FILE"):
            _signin.update(state="error", email="", message=_MSG_NO_TOKEN_VAR)
        else:
            _signin.update(state="pending", email="", message=_MSG_PENDING)
            try:
                threading.Thread(target=_run_signin, args=(owner_email or None,),
                                 name="google-signin", daemon=True).start()
            except Exception as exc:
                _log.warning("google signin thread failed: %s", type(exc).__name__)
                _signin.update(state="error", message=_MSG_FAILED)
        return dict(_signin)


if __name__ == "__main__":
    get_credentials()
    print("Google auth OK (token file written).")

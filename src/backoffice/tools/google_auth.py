"""Google OAuth. Paths come from env vars; token contents are never printed or logged."""
from __future__ import annotations

import os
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


def get_credentials(scopes: list[str] | None = None):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    scopes = scopes or SCOPES
    token_file = os.getenv("GOOGLE_TOKEN_FILE")
    creds = None
    saved = _saved_scopes(token_file) if os.path.exists(token_file) else set()
    if set(scopes) <= saved:  # superset OK; missing requested scope -> re-consent
        # load with the saved scopes so a refresh rewrite never drops scopes (e.g. Docs) from the token
        creds = Credentials.from_authorized_user_file(token_file, sorted(saved))
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    else:
        flow = InstalledAppFlow.from_client_secrets_file(os.getenv("GOOGLE_CREDENTIALS_FILE"), scopes)
        creds = flow.run_local_server(port=0)
    os.makedirs(os.path.dirname(token_file) or ".", exist_ok=True)
    with open(token_file, "w", encoding="utf-8") as f:
        f.write(creds.to_json())
    return creds


if __name__ == "__main__":
    get_credentials()
    print("Google auth OK (token file written).")

"""Google OAuth. Paths come from env vars; token contents are never printed or logged."""
from __future__ import annotations

import os
from dotenv import load_dotenv


load_dotenv(dotenv_path='.env')

SCOPES = ["https://www.googleapis.com/auth/gmail.modify", "https://www.googleapis.com/auth/calendar"]


def get_credentials(scopes: list[str] | None = None):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    scopes = scopes or SCOPES
    token_file = os.getenv("GOOGLE_TOKEN_FILE")
    creds = Credentials.from_authorized_user_file(token_file, scopes) if os.path.exists(token_file) else None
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

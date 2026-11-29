"""Manual smoke test: python -m backoffice.tools.auth_check (needs real credentials)."""
from .gmail import GmailClient

print("unread:", len(GmailClient().list_unread(5)))

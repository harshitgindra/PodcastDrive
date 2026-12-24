"""Credential-shaped fakes for redaction tests, assembled from parts.

Redaction tests need values that look exactly like real credentials, but a
literal with that shape trips secret scanners (gitleaks, trufflehog, GitHub
push protection) whether or not it works. Each value is joined at import time
so no file holds the full shape; tests/test_no_secret_shapes.py enforces that.
None of these is live: the AWS and Telegram values are those services'
documented examples, the rest are made up.
"""


def _join(*parts: str) -> str:
    return "".join(parts)


AWS_KEY_ID = _join("AKIA", "IOSFODNN7EXAMPLE")
AWS_TEMP_KEY_ID = _join("ASIA", "IOSFODNN7EXAMPLE")
AWS_KEY_ID_ALT = _join("AKIA", "ABCDEFGHIJKLMNOP")
AWS_KEY_ID_PODCASTS = _join("AKIA", "PCASTSEXAMPLE000")
AWS_SECRET_KEY = _join("wJalrXUtnFEMI", "/K7MDENG/bPxRfiCYEXAMPLEKEY")

TELEGRAM_TOKEN_SECRET = _join("AAHdqTcvCH1vGWJx", "fSeofSAs0K5PALDsawQ")
TELEGRAM_BOT_TOKEN = _join("1234567890", ":", TELEGRAM_TOKEN_SECRET)

NOTION_TOKEN = _join("ntn_", "abcdefghijklmnopqrstuvwxyz0123")
NOTION_LEGACY_TOKEN = _join("secret_", "abcdefghijklmnopqrstuvwxyz0123456789")

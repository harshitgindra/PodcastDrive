"""No tracked file may contain a string shaped like a real credential.

Secret scanners (gitleaks, trufflehog, GitHub push protection) match on shape,
not on whether a value works, so a realistic fake in a test blocks a push just
like a real key. Redaction tests build their fakes from parts in
tests/fake_secrets.py instead; this test keeps new literals from creeping back.
The patterns follow the scanners' own rules for the credential kinds this
project handles.
"""

import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

SHAPES = {
    "AWS access key id": re.compile(r"\b(?:A3T[A-Z0-9]|AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}\b"),
    "AWS secret access key": re.compile(r"(?i)aws_secret_access_key\s*[=:]\s*[\"']?[A-Za-z0-9/+=]{40}\b"),
    "Telegram bot token": re.compile(r"\b[0-9]{5,16}:A[A-Za-z0-9_-]{34}\b"),
    "Notion token": re.compile(r"\b(?:ntn_[A-Za-z0-9]{20,}|secret_[A-Za-z0-9]{32,})"),
    "GitHub token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36}\b"),
    "Slack token": re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    "JWT": re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\."),
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
}


def _tracked_text_files():
    out = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True, check=True).stdout
    for name in out.decode().split("\0"):
        path = REPO / name
        if not name or not path.is_file():
            continue
        data = path.read_bytes()
        if b"\0" in data[:8192]:
            continue
        yield name, data.decode("utf-8", errors="ignore")


def test_no_tracked_file_holds_a_credential_shaped_string():
    if not (REPO / ".git").exists():
        pytest.skip("not a git checkout")
    found = [
        f"{name}:{text.count(chr(10), 0, m.start()) + 1}: {kind}"
        for name, text in _tracked_text_files()
        for kind, shape in SHAPES.items()
        for m in shape.finditer(text)
    ]
    assert not found, "credential-shaped literals (build them in tests/fake_secrets.py):\n" + "\n".join(found)

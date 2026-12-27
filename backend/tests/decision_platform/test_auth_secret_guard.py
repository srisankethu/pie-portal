"""Production does not start on a signing secret somebody else could know.

`.env.example` prints a value and says the app will refuse it in production. It
refused only the built-in default, so that one, an empty one and a four-letter
one all started, and whoever had read the repository could sign an owner's token.

Booted in a subprocess because the refusal is at import: `app.main` is already
loaded in this process, under the settings the suite runs on.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.config import AUTH_SECRET_MIN_CHARS, settings

BACKEND = Path(__file__).resolve().parents[2]
STRONG = "k" * AUTH_SECRET_MIN_CHARS


def _boot(**env) -> subprocess.CompletedProcess:
    kept = {k: v for k, v in os.environ.items() if k not in ("APP_ENV", "AUTH_SECRET")}
    return subprocess.run(
        [sys.executable, "-c", "import app.main"], cwd=BACKEND, text=True,
        capture_output=True, env={**kept, **env}, timeout=120)


def _example_value() -> str:
    lines = (BACKEND.parent / ".env.example").read_text(encoding="utf-8").splitlines()
    return next(line.partition("=")[2] for line in lines
                if line.startswith("AUTH_SECRET="))


@pytest.mark.parametrize("secret, says", [
    ("dev-secret-change-me", "published"),
    (_example_value(), "published"),
    ("", "empty"),
    ("   ", "empty"),
    ("k" * (AUTH_SECRET_MIN_CHARS - 1), "characters long"),
])
def test_a_secret_somebody_could_know_is_named_as_one(monkeypatch, secret, says):
    monkeypatch.setattr(settings, "AUTH_SECRET", secret)
    assert says in settings.auth_secret_fault


def test_a_generated_secret_is_accepted(monkeypatch):
    monkeypatch.setattr(settings, "AUTH_SECRET", STRONG)
    assert settings.auth_secret_fault is None


def test_production_refuses_the_example_value_and_says_what_to_set():
    # The credential key is a real one, so this can only be the other guard.
    from cryptography.fernet import Fernet

    key = Fernet.generate_key().decode()
    refused = _boot(APP_ENV="production", AUTH_SECRET=_example_value(),
                    CREDENTIAL_ENCRYPTION_KEY=key)
    assert refused.returncode != 0
    assert "AUTH_SECRET is a value published" in refused.stderr
    assert "secrets.token_urlsafe(32)" in refused.stderr
    assert _example_value() not in refused.stderr

    started = _boot(APP_ENV="production", AUTH_SECRET=STRONG,
                    CREDENTIAL_ENCRYPTION_KEY=key)
    assert started.returncode == 0, started.stderr


def test_a_development_start_needs_nothing_set():
    started = _boot()
    assert started.returncode == 0, started.stderr

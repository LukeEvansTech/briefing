"""Every test starts from only the settings it names, in an empty folder. Nothing here reaches a
network: feeds, Reddit, pages and both models are stand-ins."""

import os

import pytest
from briefing import config
from briefing.db import open_db
from fastapi.testclient import TestClient
from fieldkit import testing

HOST = "briefing.example.test"
offline = pytest.fixture(autouse=True)(testing.offline)


@pytest.fixture
def settings(tmp_path, monkeypatch):
    def build(**env):
        for name in list(os.environ):
            if name.startswith(("BRIEFING_", "REDDIT_", "APNS_", "SMTP_")) or name in (
                "APP_VERSION",
                "APPRISE_URLS",
            ):
                monkeypatch.delenv(name)
        monkeypatch.setenv("BRIEFING_DATA", str(tmp_path))
        monkeypatch.setenv("BRIEFING_TZ", "UTC")
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return config.load()

    return build


@pytest.fixture
def db(settings):
    return open_db(settings().common.db_path)


@pytest.fixture
def made(settings):
    """The app with no scheduler: (client, db, settings)."""
    from briefing.web import create_app  # hosts are set before the app is built

    s = settings(BRIEFING_PUBLIC_URL=f"https://{HOST}")
    base = open_db(s.common.db_path)
    return TestClient(create_app(s, base), base_url=f"https://{HOST}"), base, s

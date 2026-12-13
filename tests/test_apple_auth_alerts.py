from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import rose_cinema.database as database
import rose_cinema.repositories.sql as sql
from rose_cinema.config import settings
from rose_cinema.services import apple_auth_alerts as alerts
from rose_cinema.services.apple_auth import AppleMusicAuth

NOW = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)


def _auth(days_left: float, invalid: bool = False, issued_days_ago: int = 150) -> AppleMusicAuth:
    return AppleMusicAuth(
        user_token="tok",
        issued_at=NOW - timedelta(days=issued_days_ago),
        expires_at=NOW + timedelta(days=days_left),
        invalid_at=NOW if invalid else None,
    )


@pytest.fixture(autouse=True)
def windows(monkeypatch):
    monkeypatch.setattr(settings, "apple_music_alert_days", 30)
    monkeypatch.setattr(settings, "apple_music_expiry_warn_days", 7)
    monkeypatch.setattr(settings, "app_url", "https://rose.example")


@pytest.mark.parametrize("days_left,invalid,expected", [
    (60, False, None),
    (30.5, False, None),
    (30, False, "early"),
    (8, False, "early"),
    (7, False, "final"),
    (0.5, False, "final"),
    (-1, False, "expired"),
    (100, True, "expired"),
])
def test_alert_level(days_left, invalid, expected):
    assert alerts.alert_level(_auth(days_left, invalid), NOW) == expected


def test_message_counts_down_and_links_to_the_app():
    subject, text = alerts.alert_message(_auth(29.9), "early", NOW)
    assert subject == "rose-cinema: Apple Music sign-in expires in about 29 days"
    assert "https://rose.example" in text and "Music Assistant" in text
    assert "Last sign-in: 2026-07-16" in text


def test_message_for_rejected_token():
    subject, text = alerts.alert_message(_auth(100, invalid=True), "expired", NOW)
    assert subject.endswith("has expired")
    assert text.startswith("Apple is rejecting")


class FakeStore:
    def __init__(self, auth, sent=None, valid=True):
        self.auth, self.sent, self.valid = auth, sent, valid
        self.mails: list[tuple[str, str]] = []
        self.marked: list[str] = []


@pytest.fixture
def store(monkeypatch):
    s = FakeStore(None)

    @asynccontextmanager
    async def fake_session():
        yield None

    class FakeRepo:
        def __init__(self, session):
            pass

        async def get(self, key):
            assert key == alerts.APPLE_MUSIC_ALERT_KEY
            return s.sent

        async def set(self, key, value):
            s.sent = value

    async def fake_load(session):
        return s.auth

    async def fake_verify(user_token, developer_token):
        if isinstance(s.valid, Exception):
            raise s.valid
        return s.valid

    async def fake_mark(user_token):
        s.marked.append(user_token)

    async def fake_send(subject, text):
        s.mails.append((subject, text))

    monkeypatch.setattr(database, "async_session", fake_session)
    monkeypatch.setattr(sql, "SqlAppSettingsRepository", FakeRepo)
    monkeypatch.setattr(alerts, "load_apple_auth", fake_load)
    monkeypatch.setattr(alerts, "verify_user_token", fake_verify)
    monkeypatch.setattr(alerts, "mark_apple_auth_invalid", fake_mark)
    monkeypatch.setattr(alerts, "send_mail", fake_send)
    monkeypatch.setattr(alerts, "mail_configured", lambda: True)
    monkeypatch.setattr(alerts, "_developer_token", lambda: "dev")
    monkeypatch.setattr(alerts, "_now", lambda: NOW)
    return s


async def test_quiet_when_far_from_expiry(store):
    store.auth = _auth(90)
    assert await alerts.check_apple_auth_expiry() is None
    assert store.mails == []


async def test_each_level_mailed_once(store, monkeypatch):
    store.auth = _auth(20)
    assert await alerts.check_apple_auth_expiry() == "early"
    assert await alerts.check_apple_auth_expiry() is None
    store.auth.expires_at = NOW + timedelta(days=5)
    assert await alerts.check_apple_auth_expiry() == "final"
    assert await alerts.check_apple_auth_expiry() is None
    assert len(store.mails) == 2


async def test_rejection_marks_invalid_and_mails_once(store):
    store.auth, store.valid = _auth(90), False
    assert await alerts.check_apple_auth_expiry() == "expired"
    assert store.marked == ["tok"]
    assert store.sent["levels"] == ["early", "expired", "final"]
    assert await alerts.check_apple_auth_expiry() is None
    assert len(store.mails) == 1


async def test_new_sign_in_starts_over(store):
    store.auth = _auth(20)
    await alerts.check_apple_auth_expiry()
    store.auth = _auth(20, issued_days_ago=160)  # a different sign-in
    assert await alerts.check_apple_auth_expiry() == "early"
    assert len(store.mails) == 2


async def test_apple_outage_is_not_a_rejection(store):
    store.auth = _auth(90)
    store.valid = httpx.ConnectError("down")
    assert await alerts.check_apple_auth_expiry() is None
    assert store.marked == [] and store.mails == []


async def test_failed_send_is_retried_next_time(store, monkeypatch):
    store.auth = _auth(20)

    async def boom(subject, text):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(alerts, "send_mail", boom)
    with pytest.raises(RuntimeError):
        await alerts.check_apple_auth_expiry()
    assert store.sent is None


async def test_disabled_without_mail_config(store, monkeypatch):
    store.auth = _auth(-1)
    monkeypatch.setattr(alerts, "mail_configured", lambda: False)
    assert await alerts.check_apple_auth_expiry() is None

"""Daily email warning before the Apple Music sign-in lapses.

Apple's music user token can't be renewed; it lasts about six months and then
needs an interactive sign-in. Once a day this asks Apple whether the stored
token still works (a rejection marks it invalid) and emails when it's inside
the early or final warning window, or has expired. Each level is mailed once per
sign-in; a new sign-in starts over.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import httpx

from rose_cinema.config import settings
from rose_cinema.services.apple_auth import (
    AppleMusicAuth,
    load_apple_auth,
    mark_apple_auth_invalid,
    verify_user_token,
)
from rose_cinema.services.mail import mail_configured, send_mail

logger = logging.getLogger(__name__)

APPLE_MUSIC_ALERT_KEY = "apple_music_auth_alerts"
LEVELS = ("early", "final", "expired")  # increasing urgency


def _now() -> datetime:
    return datetime.now(timezone.utc)


def alert_level(auth: AppleMusicAuth, now: datetime | None = None) -> str | None:
    now = now or _now()
    if auth.invalid_at is not None or now >= auth.expires_at:
        return "expired"
    days_left = (auth.expires_at - now).total_seconds() / 86400
    if days_left <= settings.apple_music_expiry_warn_days:
        return "final"
    if days_left <= settings.apple_music_alert_days:
        return "early"
    return None


def alert_message(auth: AppleMusicAuth, level: str, now: datetime | None = None) -> tuple[str, str]:
    now = now or _now()
    signed_in = auth.issued_at.strftime("%Y-%m-%d")
    if level == "expired":
        subject = "rose-cinema: Apple Music sign-in has expired"
        if auth.invalid_at is not None:
            state = "Apple is rejecting the Apple Music sign-in, so playback won't work."
        else:
            state = "The Apple Music sign-in has probably expired, so playback won't work."
    else:
        days = max(0, int((auth.expires_at - now).total_seconds() // 86400))
        subject = f"rose-cinema: Apple Music sign-in expires in about {days} days"
        state = (
            f"The Apple Music sign-in expires in about {days} days "
            f"(around {auth.expires_at:%Y-%m-%d})."
        )
    where = f"Open {settings.app_url}" if settings.app_url else "Open rose-cinema"
    text = (
        f"{state}\n\n"
        f"{where} and click Reauth Apple Music (top right) to sign in again. "
        "That updates Music Assistant as well.\n\n"
        f"Last sign-in: {signed_in}. Apple's tokens last about six months "
        "and can't be renewed without signing in."
    )
    return subject, text


def _developer_token() -> str:
    from rose_cinema.services.musickit import _get_token

    return _get_token()


async def check_apple_auth_expiry() -> str | None:
    """Run the daily check. Returns the level mailed, if any."""
    from rose_cinema.database import async_session
    from rose_cinema.repositories.sql import SqlAppSettingsRepository

    if not mail_configured():
        return None
    async with async_session() as session:
        auth = await load_apple_auth(session)
        sent = await SqlAppSettingsRepository(session).get(APPLE_MUSIC_ALERT_KEY)
    if auth is None:
        return None

    if auth.invalid_at is None:
        try:
            valid = await verify_user_token(auth.user_token, _developer_token())
        except (RuntimeError, httpx.HTTPError) as exc:
            logger.warning("Apple Music token check skipped: %s", exc)
            valid = None
        if valid is False:
            await mark_apple_auth_invalid(auth.user_token)
            auth.invalid_at = _now()

    level = alert_level(auth)
    issued = auth.issued_at.isoformat()
    already = (
        set(sent.get("levels", []))
        if isinstance(sent, dict) and sent.get("issued_at") == issued else set()
    )
    if level is None or level in already:
        return None

    subject, text = alert_message(auth, level)
    await send_mail(subject, text)
    logger.info("Sent Apple Music %s alert email", level)
    # Lower levels count as covered, so a token found already expired gets one email.
    covered = already | set(LEVELS[: LEVELS.index(level) + 1])
    async with async_session() as session:
        await SqlAppSettingsRepository(session).set(
            APPLE_MUSIC_ALERT_KEY, {"issued_at": issued, "levels": sorted(covered)}
        )
    return level

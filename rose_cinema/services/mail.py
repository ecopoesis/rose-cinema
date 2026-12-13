"""Send email through a TrueNAS box's mail settings (its `mail.send` API).

Uses TrueNAS's JSON-RPC websocket API with an API key whose user only has the
MAIL_WRITE role. TrueNAS's REST API refuses `mail.send` for such a key; the
websocket API allows it. Mail goes to the TrueNAS admin's address, so
rose-cinema doesn't need to store a recipient.
"""
from __future__ import annotations

import asyncio
import json
import logging
import ssl

import websockets

from rose_cinema.config import settings

logger = logging.getLogger(__name__)


def mail_configured() -> bool:
    return bool(settings.truenas_mail_url and settings.truenas_mail_api_key)


async def send_mail(subject: str, text: str, timeout: float = 60) -> None:
    """Send an email and wait for TrueNAS to report it sent. Raises on failure."""
    await asyncio.wait_for(_send(subject, text), timeout)


async def _send(subject: str, text: str) -> None:
    ctx = None
    if settings.truenas_mail_url.startswith("wss://"):
        ctx = ssl.create_default_context()
        if not settings.truenas_mail_verify_tls:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE

    async with websockets.connect(settings.truenas_mail_url, ssl=ctx) as ws:
        next_id = 0

        async def call(method: str, params: list):
            nonlocal next_id
            next_id += 1
            await ws.send(json.dumps(
                {"jsonrpc": "2.0", "id": next_id, "method": method, "params": params}
            ))
            while True:
                msg = json.loads(await ws.recv())
                if msg.get("id") == next_id:
                    if "error" in msg:
                        raise RuntimeError(f"TrueNAS {method} failed: {msg['error']}")
                    return msg.get("result")

        if not await call("auth.login_with_api_key", [settings.truenas_mail_api_key]):
            raise RuntimeError("TrueNAS rejected the mail API key")
        job_id = await call("mail.send", [{"subject": subject, "text": text}])
        while True:
            jobs = await call("core.get_jobs", [[["id", "=", job_id]]])
            state = jobs[0]["state"] if jobs else None
            if state == "SUCCESS":
                return
            if state in ("FAILED", "ABORTED"):
                raise RuntimeError(f"TrueNAS mail.send job {state}: {jobs[0].get('error')}")
            await asyncio.sleep(1)

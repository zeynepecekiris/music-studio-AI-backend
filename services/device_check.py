"""
Apple DeviceCheck: remembers that a device already used its free song, across
reinstalls and new accounts. We keep nothing about the device ourselves; Apple
stores two bits per device for this app and we use bit0 = "free song used".

The app sends a fresh DCDevice token in the X-Device-Token header.
https://developer.apple.com/documentation/devicecheck/accessing-and-modifying-per-device-data
"""
import logging
import time
import uuid
from typing import Optional

import httpx
from jose import jwt

from config.settings import settings

logger = logging.getLogger(__name__)

_jwt_cache = {"at": 0.0, "token": ""}


class InvalidDeviceToken(Exception):
    pass


def enabled() -> bool:
    return bool(settings.DEVICECHECK_TEAM_ID and settings.DEVICECHECK_KEY_ID and settings.DEVICECHECK_PRIVATE_KEY)


def _base_url() -> str:
    host = "api.development.devicecheck.apple.com" if settings.DEVICECHECK_DEVELOPMENT else "api.devicecheck.apple.com"
    return f"https://{host}/v1"


def _auth_jwt() -> str:
    # Apple accepts a token for up to an hour; renew every 30 minutes
    if time.time() - _jwt_cache["at"] > 30 * 60:
        key = settings.DEVICECHECK_PRIVATE_KEY.replace("\\n", "\n")
        _jwt_cache["token"] = jwt.encode(
            {"iss": settings.DEVICECHECK_TEAM_ID, "iat": int(time.time())},
            key,
            algorithm="ES256",
            headers={"kid": settings.DEVICECHECK_KEY_ID},
        )
        _jwt_cache["at"] = time.time()
    return _jwt_cache["token"]


def _body(device_token: str, **extra) -> dict:
    return {
        "device_token": device_token,
        "transaction_id": str(uuid.uuid4()),
        "timestamp": int(time.time() * 1000),
        **extra,
    }


async def free_song_used(device_token: str) -> Optional[bool]:
    """True/False from Apple; None if Apple couldn't be reached (caller decides)."""
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.post(
                f"{_base_url()}/query_two_bits",
                json=_body(device_token),
                headers={"Authorization": f"Bearer {_auth_jwt()}"},
            )
    except httpx.HTTPError as e:
        logger.warning("DeviceCheck unreachable: %s", e)
        return None
    if r.status_code == 400:
        raise InvalidDeviceToken(r.text[:200])
    if r.status_code != 200:
        logger.warning("DeviceCheck query failed: %s %s", r.status_code, r.text[:200])
        return None
    # A device Apple has never seen answers 200 with a plain-text body
    try:
        return bool(r.json().get("bit0"))
    except ValueError:
        return False


async def mark_free_song_used(device_token: str) -> None:
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.post(
                f"{_base_url()}/update_two_bits",
                json=_body(device_token, bit0=True),
                headers={"Authorization": f"Bearer {_auth_jwt()}"},
            )
        if r.status_code != 200:
            logger.warning("DeviceCheck update failed: %s %s", r.status_code, r.text[:200])
    except httpx.HTTPError as e:
        logger.warning("DeviceCheck unreachable on update: %s", e)

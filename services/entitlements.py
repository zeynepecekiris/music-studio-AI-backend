"""
Subscription status from RevenueCat (REST API v1, secret key).

The app identifies buyers with Purchases.logIn(email), so the RevenueCat app
user id is the account email.
"""
import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

import httpx

from config.plans import PLAN_BY_PRODUCT
from config.settings import settings

logger = logging.getLogger(__name__)

RC_API = "https://api.revenuecat.com/v1/subscribers"
PERIOD_LENGTH = {"weekly": timedelta(days=7), "monthly": timedelta(days=31)}
CACHE_TTL = 120              # seconds; generate always asks fresh
CACHE_TTL_NOT_PRO = 10       # short, so a purchase shows up right away
STALE_OK = 24 * 3600         # RevenueCat down: trust an answer up to a day old
_cache: dict = {}            # email -> (fetched_at, Optional[Subscription])


class SubscriptionUnavailable(Exception):
    """RevenueCat couldn't be reached and nothing recent is cached."""


@dataclass
class Subscription:
    plan: str                    # weekly | monthly
    product_id: str
    period_start: datetime       # naive UTC, like the rest of the database
    expires_at: Optional[datetime]


def enabled() -> bool:
    return bool(settings.REVENUECAT_SECRET_KEY)


def _parse(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)


def _active_subscription(subscriber: dict) -> Optional[Subscription]:
    now = datetime.utcnow()
    best = None
    # Same rule as the app (ProContext): any active entitlement counts as Pro
    for ent in (subscriber.get("entitlements") or {}).values():
        expires = _parse(ent.get("grace_period_expires_date")) or _parse(ent.get("expires_date"))
        if expires is not None and expires <= now:
            continue
        product_id = ent.get("product_identifier") or ""
        sub = (subscriber.get("subscriptions") or {}).get(product_id) or {}
        plan = PLAN_BY_PRODUCT.get(product_id, "monthly")
        # purchase_date of a subscription is the start of the current billing period
        start = _parse(sub.get("purchase_date")) or _parse(ent.get("purchase_date"))
        floor = now - PERIOD_LENGTH[plan]
        # Lifetime/promotional grants or odd dates: fall back to a rolling period
        if start is None or start < floor or start > now:
            start = floor
        cand = Subscription(plan=plan, product_id=product_id, period_start=start, expires_at=expires)
        if best is None or (cand.expires_at or datetime.max) > (best.expires_at or datetime.max):
            best = cand
    return best


async def get_subscription(email: str, fresh: bool = False) -> Optional[Subscription]:
    """The account's active subscription, or None if it isn't Pro."""
    key = email.lower()
    cached = _cache.get(key)
    if cached and not fresh and time.time() - cached[0] < (CACHE_TTL if cached[1] else CACHE_TTL_NOT_PRO):
        return cached[1]
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.get(
                f"{RC_API}/{quote(email, safe='')}",
                headers={"Authorization": f"Bearer {settings.REVENUECAT_SECRET_KEY}"},
            )
        r.raise_for_status()
        sub = _active_subscription(r.json().get("subscriber") or {})
    except Exception as e:
        if cached and time.time() - cached[0] < STALE_OK:
            logger.warning("RevenueCat unreachable (%s); using cached status for %s", e, key)
            return cached[1]
        logger.error("RevenueCat unreachable: %s", e)
        raise SubscriptionUnavailable() from e
    _cache[key] = (time.time(), sub)
    return sub


async def _set_attributes(email: str, attributes: dict) -> None:
    try:
        now_ms = int(time.time() * 1000)
        body = {"attributes": {k: {"value": v, "updated_at_ms": now_ms} for k, v in attributes.items()}}
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.post(
                f"{RC_API}/{quote(email, safe='')}/attributes",
                json=body,
                headers={"Authorization": f"Bearer {settings.REVENUECAT_SECRET_KEY}"},
            )
        r.raise_for_status()
    except Exception as e:
        logger.warning("Could not set RevenueCat attributes for %s: %s", email, e)


def set_attributes_later(email: str, attributes: dict) -> None:
    """Fire-and-forget custom attributes, so RevenueCat data can be split by them."""
    if enabled():
        asyncio.create_task(_set_attributes(email, attributes))

"""
Who may make a song, and how long it may be. All checks happen here, on the server.

- Pro (RevenueCat): up to SONG_QUOTA[plan] songs per billing period.
- Everyone else: one free song of FREE_SONG_SECONDS, once per account and,
  when DeviceCheck is configured, once per device.
- Otherwise: 402 with a code the app turns into the paywall.

Only for apps that say they know about credits (X-Client-Features: song-credits,
sent from 1.1.3 on). Older ones can't show "no credits left", so for them
nothing is counted, as before this feature.

reserve() writes the ledger row before ElevenLabs is called; release() removes
it if the song fails, so a failed song never costs a credit.
"""
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from config.plans import FREE_SONG_SECONDS, SONG_QUOTA
from db.models import SongGeneration, User
from services import device_check, entitlements
from services.analytics import log_event

logger = logging.getLogger(__name__)


@dataclass
class Reservation:
    kind: str                      # free | pro | legacy
    duration: int                  # seconds ElevenLabs will be asked for
    row_id: Optional[str] = None
    plan: Optional[str] = None
    device_token: Optional[str] = None


def client_counts(features: Optional[str]) -> bool:
    return "song-credits" in [f.strip() for f in (features or "").split(",")]


def _paywall(user: User, reason: str, **extra) -> HTTPException:
    log_event(user.id, "paywall_required", {"reason": reason, **extra})
    return HTTPException(status_code=402, detail={"code": "PAYWALL", "reason": reason, **extra})


def _unavailable() -> HTTPException:
    return HTTPException(status_code=503, detail={"code": "SUBSCRIPTION_CHECK_UNAVAILABLE"})


def _used_this_period(db: Session, user: User, since: datetime) -> int:
    return db.query(SongGeneration).filter(
        SongGeneration.user_id == user.id,
        SongGeneration.kind == "pro",
        SongGeneration.created_at >= since,
    ).count()


def _free_song_used(db: Session, user: User) -> bool:
    return db.query(SongGeneration.id).filter(
        SongGeneration.user_id == user.id, SongGeneration.kind == "free"
    ).first() is not None


async def reserve(db: Session, user: User, requested_duration: int, device_token: Optional[str],
                  features: Optional[str] = None) -> Reservation:
    if not entitlements.enabled():
        # Not configured yet: behave like before this feature (no server checks)
        logger.warning("REVENUECAT_SECRET_KEY not set; song credits are not enforced")
        return Reservation(kind="legacy", duration=requested_duration)
    if not client_counts(features):
        return Reservation(kind="legacy", duration=requested_duration)

    try:
        sub = await entitlements.get_subscription(user.email, fresh=True)
    except entitlements.SubscriptionUnavailable:
        raise _unavailable()

    # One request at a time per user, so parallel requests can't overspend
    db.query(User).filter(User.id == user.id).with_for_update().first()

    if sub:
        quota = SONG_QUOTA[sub.plan]
        used = _used_this_period(db, user, sub.period_start)
        if used >= quota:
            db.rollback()
            raise _paywall(user, "quota", plan=sub.plan, quota=quota,
                           resets_at=sub.expires_at.isoformat() + "Z" if sub.expires_at else None)
        row = SongGeneration(user_id=user.id, kind="pro", plan=sub.plan, duration=requested_duration)
        db.add(row)
        db.commit()
        return Reservation(kind="pro", duration=requested_duration, row_id=row.id, plan=sub.plan)

    if _free_song_used(db, user):
        db.rollback()
        raise _paywall(user, "free_used")

    if device_check.enabled():
        if not device_token:
            db.rollback()
            raise _paywall(user, "device_unverified")
        try:
            used_on_device = await device_check.free_song_used(device_token)
        except device_check.InvalidDeviceToken:
            db.rollback()
            raise _paywall(user, "device_unverified")
        if used_on_device:
            db.rollback()
            raise _paywall(user, "device_used")
        # None = Apple unreachable: the account check above still applies

    row = SongGeneration(user_id=user.id, kind="free", duration=FREE_SONG_SECONDS)
    db.add(row)
    try:
        db.commit()
    except Exception:
        # Unique index: a parallel request took the free song first
        db.rollback()
        raise _paywall(user, "free_used")
    return Reservation(kind="free", duration=FREE_SONG_SECONDS, row_id=row.id, device_token=device_token)


def release(db: Session, res: Reservation) -> None:
    """The song failed: give the credit back."""
    if not res.row_id:
        return
    try:
        db.rollback()
        db.query(SongGeneration).filter(SongGeneration.id == res.row_id).delete()
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Could not release song credit %s", res.row_id)


async def confirm(user: User, res: Reservation, song_id: str) -> None:
    """The song was made: record what the free song needs remembered."""
    if res.kind != "free":
        return
    if res.device_token and device_check.enabled():
        await device_check.mark_free_song_used(res.device_token)
    log_event(user.id, "free_song_used", {"song_id": song_id, "seconds": res.duration})
    entitlements.set_attributes_later(user.email, {"free_song_used_at": datetime.utcnow().isoformat() + "Z"})


async def status(db: Session, user: User, device_token: Optional[str], features: Optional[str] = None) -> dict:
    """What the Studio screen shows: credits left, or whether the free song is still there."""
    out = {
        "enforced": entitlements.enabled() and client_counts(features),
        "is_pro": False,
        "plan": None,
        "quota": None,
        "used": 0,
        "remaining": None,
        "resets_at": None,
        "free_song_available": False,
        "free_song_seconds": FREE_SONG_SECONDS,
        "plans": dict(SONG_QUOTA),   # so the app's texts follow config/plans.py
    }
    if not out["enforced"]:
        return out
    try:
        sub = await entitlements.get_subscription(user.email)
    except entitlements.SubscriptionUnavailable:
        raise _unavailable()
    if sub:
        quota = SONG_QUOTA[sub.plan]
        used = _used_this_period(db, user, sub.period_start)
        out.update(is_pro=True, plan=sub.plan, quota=quota, used=used,
                   remaining=max(0, quota - used),
                   resets_at=sub.expires_at.isoformat() + "Z" if sub.expires_at else None)
        return out
    available = not _free_song_used(db, user)
    if available and device_check.enabled() and device_token:
        try:
            available = not await device_check.free_song_used(device_token)
        except device_check.InvalidDeviceToken:
            pass  # generate will check again
    out["free_song_available"] = available
    return out

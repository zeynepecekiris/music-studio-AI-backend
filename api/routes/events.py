"""
Product analytics from the app (paywall views, purchases). The server logs its
own events too (free_song_used, paywall_required) via services.analytics.

Join with RevenueCat on users.email (= RevenueCat app user id).
"""
import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from db.models import User
from services.analytics import log_event
from services.auth_service import get_current_user

router = APIRouter(prefix="/api/events", tags=["analytics"])

APP_EVENTS = {
    "paywall_shown",        # props: trigger (free_used | quota | device_used | manual | ...), placement
    "paywall_closed",       # props: trigger, result (purchased | declined | restored)
    "purchase_completed",   # props: trigger, product_id
    "free_song_offered",    # the Studio showed "your free 30-second song"
    "free_gift_shown",      # the gift screen on the way into the app
    "free_gift_started",
    "free_gift_skipped",
    "free_ad_tapped",       # the ad among the home cards; props: action (make | invite)
    "friend_invited",       # props: from
}


class EventIn(BaseModel):
    name: str = Field(..., max_length=48)
    props: Optional[dict] = None


@router.post("", status_code=204)
def track(event: EventIn, current_user: User = Depends(get_current_user)):
    if event.name not in APP_EVENTS:
        raise HTTPException(status_code=400, detail="Unknown event")
    props = event.props or {}
    if len(json.dumps(props, default=str)) > 2000:
        raise HTTPException(status_code=400, detail="props too large")
    log_event(current_user.id, event.name, props)

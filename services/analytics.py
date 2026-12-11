"""Product analytics events, stored in analytics_events. Never breaks the caller."""
import logging
from typing import Optional

from db.models import AnalyticsEvent
from db.session import SessionLocal

logger = logging.getLogger(__name__)


def log_event(user_id: Optional[str], name: str, props: Optional[dict] = None) -> None:
    # Own session: an event must not be lost with (or break) the caller's transaction
    db = SessionLocal()
    try:
        db.add(AnalyticsEvent(user_id=user_id, name=name, props=props or {}))
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Could not log analytics event %s", name)
    finally:
        db.close()

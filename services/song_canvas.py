"""
"Canvas oluştur" (Pro): a short AI video made for one song, looped behind it in
the feed. Text-to-video with Kling through fal.ai (services/fal_video_service).

Every video costs real money, so it fails closed: without a RevenueCat key the
server can't tell who is Pro and nobody can make one. Rows in song_canvases are
the ledger; a failed video doesn't count against the quota.
"""
import asyncio
import logging
import os
import subprocess
import tempfile
import threading
import uuid
from datetime import datetime, timedelta
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from config.plans import CANVAS_QUOTA
from config.settings import settings
from db.base import SessionLocal
from db.models import Song, SongCanvas, User
from services import entitlements
from services.analytics import log_event
from services.media import ffmpeg_path, media_bytes
from services.song_sync import lyric_lines
from services.storage_service import upload_file

log = logging.getLogger(__name__)

W, H, FPS = 960, 596, 24       # the feed card's shape, like the built-in canvases
FADE = 0.7                     # seconds of the end blended into the start, so it loops
STALE = timedelta(minutes=15)

MOODS = {
    "happy": "bright, joyful, sunlit", "sad": "melancholic, soft rain light", "romantic": "warm, intimate, golden hour",
    "energetic": "dynamic, vivid, high contrast", "calm": "serene, slow, gentle light", "nostalgic": "faded film colors, nostalgic",
    "melancholic": "moody, blue dusk", "upbeat": "colorful, playful", "relaxed": "easygoing, soft light",
    "dark": "dark, mysterious, low key light", "dreamy": "ethereal, hazy, dreamlike",
}


class UnsafePrompt(Exception):
    pass


def enabled() -> bool:
    return bool(settings.FAL_KEY) and entitlements.enabled()


def _used(db: Session, user_id: str, since: datetime) -> int:
    return db.query(SongCanvas).filter(
        SongCanvas.user_id == user_id, SongCanvas.status != "failed", SongCanvas.created_at >= since).count()


def latest(db: Session, song_id: str) -> Optional[SongCanvas]:
    return db.query(SongCanvas).filter(SongCanvas.song_id == song_id).order_by(SongCanvas.created_at.desc()).first()


def status(db: Session, song: Song) -> dict:
    row = latest(db, song.id)
    state = row.status if row else "none"
    if state == "processing" and datetime.utcnow() - row.created_at > STALE:
        state = "failed"  # lost to a restart
    return {"status": state, "canvas_url": song.canvas_url, "canvas_poster_url": song.canvas_poster_url}


async def quota(db: Session, user: User) -> dict:
    """What the button shows."""
    out = {"enabled": enabled(), "is_pro": False, "quota": 0, "used": 0, "remaining": 0}
    if not out["enabled"]:
        return out
    try:
        sub = await entitlements.get_subscription(user.email)
    except entitlements.SubscriptionUnavailable:
        raise HTTPException(status_code=503, detail={"code": "SUBSCRIPTION_CHECK_UNAVAILABLE"})
    if sub:
        n, used = CANVAS_QUOTA[sub.plan], _used(db, user.id, sub.period_start)
        out.update(is_pro=True, quota=n, used=used, remaining=max(0, n - used))
    return out


async def create(db: Session, user: User, song: Song, idea: Optional[str]) -> SongCanvas:
    if not enabled():
        raise HTTPException(status_code=503, detail={"code": "CANVAS_UNAVAILABLE"})
    try:
        sub = await entitlements.get_subscription(user.email, fresh=True)
    except entitlements.SubscriptionUnavailable:
        raise HTTPException(status_code=503, detail={"code": "SUBSCRIPTION_CHECK_UNAVAILABLE"})
    if not sub:
        log_event(user.id, "paywall_required", {"reason": "canvas_pro"})
        raise HTTPException(status_code=402, detail={"code": "PAYWALL", "reason": "canvas_pro"})

    # One request at a time per user, so parallel requests can't overspend
    db.query(User).filter(User.id == user.id).with_for_update().first()
    # Jobs lost to a restart are given back
    db.query(SongCanvas).filter(
        SongCanvas.user_id == user.id, SongCanvas.status == "processing",
        SongCanvas.created_at < datetime.utcnow() - STALE).update({"status": "failed"})
    busy = db.query(SongCanvas).filter(SongCanvas.song_id == song.id, SongCanvas.status == "processing").first()
    if busy:
        db.commit()
        return busy
    n = CANVAS_QUOTA[sub.plan]
    if _used(db, user.id, sub.period_start) >= n:
        db.commit()
        raise HTTPException(status_code=429, detail={
            "code": "CANVAS_QUOTA", "quota": n,
            "resets_at": sub.expires_at.isoformat() + "Z" if sub.expires_at else None})
    row = SongCanvas(song_id=song.id, user_id=user.id, status="processing", idea=idea)
    db.add(row)
    db.commit()
    log_event(user.id, "canvas_started", {"song_id": song.id})
    threading.Thread(target=_run, args=(row.id,), daemon=True).start()
    return row


# ---- the job ----

def build_prompt(song: Song, idea: Optional[str]) -> str:
    """The video's scene: the user's own idea, or images from the song's words."""
    lines = [" ".join(line) for line in lyric_lines(song.lyrics)][:4]
    scene = idea or (f"A scene inspired by a song called \"{song.title}\"" + (f": {' / '.join(lines)}" if lines else ""))
    genre = (song.genre or "pop").replace("_", " ")
    return (
        f"{scene[:400]}. Cinematic background loop for a {genre} song, {MOODS.get(song.mood, 'atmospheric')}. "
        "One continuous shot, slow steady camera, subtle repeating motion, rich color and depth. "
        "No text, no captions, no logos, no recognizable real people."
    )


def _check_safe(text: str) -> None:
    """The video is shown to everyone in the feed. If the check can't run, no video is made."""
    import openai
    result = openai.OpenAI(api_key=settings.OPENAI_API_KEY, timeout=20).moderations.create(
        model="omni-moderation-latest", input=text)
    if result.results[0].flagged:
        raise UnsafePrompt()


def make_loop(video: bytes) -> tuple[bytes, bytes]:
    """Crop to the card, blend the end into the start, shrink. Returns (mp4, first frame jpg)."""
    with tempfile.TemporaryDirectory() as tmp:
        src, out, jpg = (os.path.join(tmp, n) for n in ("in.mp4", "out.mp4", "poster.jpg"))
        with open(src, "wb") as f:
            f.write(video)
        ff = ffmpeg_path()
        fit = (f"fps={FPS},scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
               "setsar=1,format=yuv420p,trim=0:5,setpts=PTS-STARTPTS")
        graph = (
            f"[0:v]{fit},split[a][b];"
            f"[a]trim=start={FADE},setpts=PTS-STARTPTS,settb=1/{FPS}[body];"
            f"[b]trim=end={FADE},setpts=PTS-STARTPTS,settb=1/{FPS}[head];"
            f"[body][head]xfade=transition=fade:duration={FADE}:offset={5 - 2 * FADE:.2f},format=yuv420p[v]"
        )
        # few threads and a fast preset: this runs next to the web server
        subprocess.run([ff, "-y", "-v", "error", "-i", src, "-filter_complex", graph, "-map", "[v]", "-an",
                        "-c:v", "libx264", "-profile:v", "high", "-preset", "veryfast", "-threads", "2", "-crf", "26",
                        "-movflags", "+faststart", out], check=True, capture_output=True, timeout=180)
        subprocess.run([ff, "-y", "-v", "error", "-i", out, "-frames:v", "1", "-q:v", "4", jpg],
                       check=True, capture_output=True, timeout=60)
        with open(out, "rb") as a, open(jpg, "rb") as b:
            return a.read(), b.read()


def _run(canvas_id: str) -> None:
    from services.fal_video_service import fal_video_service
    db = SessionLocal()
    try:
        row = db.query(SongCanvas).filter(SongCanvas.id == canvas_id).first()
        song = db.query(Song).filter(Song.id == row.song_id).first() if row else None
        if not song:
            return
        prompt = build_prompt(song, row.idea)
        song_id, user_id = song.id, row.user_id
        db.commit()  # don't hold a connection open during the minutes of waiting
        _check_safe(prompt)
        video, poster = make_loop(media_bytes(fal_video_service.text_to_video(prompt)))
        name = uuid.uuid4().hex[:12]  # a new name each time: the app and CDN cache by URL
        video_url = asyncio.run(upload_file(video, f"canvas/{song_id}", f"{name}.mp4", "video/mp4"))
        poster_url = asyncio.run(upload_file(poster, f"canvas/{song_id}", f"{name}.jpg", "image/jpeg"))
        db.query(Song).filter(Song.id == song_id).update({"canvas_url": video_url, "canvas_poster_url": poster_url})
        db.query(SongCanvas).filter(SongCanvas.id == canvas_id).update({"status": "ready"})
        db.commit()
        log_event(user_id, "canvas_ready", {"song_id": song_id})
    except Exception as e:
        if isinstance(e, UnsafePrompt):
            log.info("canvas: prompt rejected for %s", canvas_id)
        else:
            log.exception("canvas: failed for %s", canvas_id)
        db.rollback()
        db.query(SongCanvas).filter(SongCanvas.id == canvas_id).update({"status": "failed"})
        db.commit()
    finally:
        db.close()

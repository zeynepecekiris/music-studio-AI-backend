"""
Feed items sent to a friend in a message: what the chat shows of them.

Looked up when the message is read, so an edited, deleted or expired item (or
one by somebody the reader blocked) is never shown from an old copy.
"""
from datetime import datetime
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from db.models import Activity, MusicStory, Song, User, WallPost

TYPES = {"post", "story", "activity"}


def _user(u: User) -> dict:
    return {"id": u.id, "username": u.username, "display_name": u.display_name, "avatar_url": u.avatar_url}


def _song(s: Optional[Song]) -> Optional[dict]:
    if not s:
        return None
    return {"id": s.id, "title": s.title, "audio_url": s.audio_url, "cover_art_url": s.cover_art_url,
            "genre": s.genre, "duration": s.duration, "lyrics": s.lyrics, "mood": s.mood}


def preview(db: Session, type_: str, id_: str, hidden: Iterable[str] = ()) -> dict:
    """{type, id, available, author, text, song, ...}; only type, id and available when it is gone."""
    gone = {"type": type_, "id": id_, "available": False}
    if type_ == "post":
        p = db.query(WallPost).filter(WallPost.id == id_, WallPost.deleted_at.is_(None)).first()
        if not p or p.author_id in hidden or p.wall_owner_id in hidden:
            return gone
        quoted = p.quote_post if p.quote_post and not p.quote_post.deleted_at else None
        if quoted and quoted.author_id in hidden:
            quoted = None
        song = p.song or (quoted.song if quoted else None)
        if not song and p.quote_song and p.quote_song.user_id not in hidden:
            song = p.quote_song
        return {**gone, "available": True, "author": _user(p.author), "created_at": p.created_at.isoformat(),
                "text": p.content, "song": _song(song),
                # their words stay theirs
                "quote": {"author": _user(quoted.author), "text": quoted.content} if quoted else None}
    if type_ == "story":
        s = db.query(MusicStory).filter(MusicStory.id == id_, MusicStory.expires_at > datetime.utcnow()).first()
        if not s or s.user_id in hidden:
            return gone
        return {**gone, "available": True, "author": _user(s.user), "created_at": s.created_at.isoformat(),
                "expires_at": s.expires_at.isoformat(), "text": s.caption, "style": s.style, "song": _song(s.song)}
    a = db.query(Activity).filter(Activity.id == id_).first()
    if not a or a.actor_id in hidden:
        return gone
    data = a.data or {}
    return {**gone, "available": True, "author": _user(a.actor), "created_at": a.created_at.isoformat(),
            "kind": a.kind, "data": data, "text": data.get("bio"), "song": _song(a.song)}


def fallback_text(item: dict) -> str:
    """For app versions that don't know shared items: better than an empty bubble."""
    if not item["available"]:
        return "📌"
    name = item["author"]["display_name"] or item["author"]["username"]
    return f"📌 {name}: {item['text']}" if item.get("text") else f"📌 {name}"

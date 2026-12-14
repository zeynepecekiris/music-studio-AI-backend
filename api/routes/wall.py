"""
Profile walls (Twitter-like posts on a user's profile).

Rules (the API enforces them; the app only hides buttons):
- Anyone can read any wall (profiles are public, see songs.can_view_profile).
- You can always post on your own wall; on someone else's only if you're friends.
- Text up to 280 characters, a song of your own, or both.
- Anyone can be mentioned (found by searching their name).
- The author or the wall owner can delete a post (soft delete).
"""
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, joinedload

from api.routes.songs import can_view_profile
from db.models import Friendship, FriendshipStatus, PostMention, Song, User, WallPost
from db.session import get_db
from services.auth_service import get_current_user, get_optional_user
from services.moderation import hidden_user_ids
from services.push import notify, _display

router = APIRouter(tags=["wall"])

MAX_POST_CHARS = 280
MAX_MENTIONS = 10


class CreatePostRequest(BaseModel):
    content: Optional[str] = Field(None, max_length=MAX_POST_CHARS)
    song_id: Optional[str] = None
    mention_ids: List[str] = Field(default_factory=list, max_length=MAX_MENTIONS)
    # Quote someone's post or any public song, with your own words on top
    quote_post_id: Optional[str] = None
    quote_song_id: Optional[str] = None
    # Post the song as a music clip (needs song_id)
    is_clip: bool = False


def _friend_ids(db: Session, user_id: str) -> set:
    rows = db.query(Friendship.requester_id, Friendship.addressee_id).filter(
        Friendship.status == FriendshipStatus.accepted,
        (Friendship.requester_id == user_id) | (Friendship.addressee_id == user_id),
    ).all()
    return {a if b == user_id else b for a, b in rows}


def _mini_user(u: User) -> dict:
    return {
        "id": u.id,
        "username": u.username,
        "display_name": u.display_name,
        "avatar_url": u.avatar_url,
        "country_code": u.country_code,
        "city": u.city,
    }


def _song_mini(s) -> Optional[dict]:
    if not s:
        return None
    return {
        "id": s.id,
        "title": s.title,
        "audio_url": s.audio_url,
        "cover_art_url": s.cover_art_url,
        "canvas_url": s.canvas_url,
        "canvas_poster_url": s.canvas_poster_url,
        "genre": s.genre,
        "duration": s.duration,
        "lyrics": s.lyrics,  # the feed's "Lyrics" button
    }


def _quote_dict(post: WallPost) -> Optional[dict]:
    if post.quote_song:
        return {"type": "song", "song": _song_mini(post.quote_song),
                "user": _mini_user(post.quote_song.user) if post.quote_song.user else None}
    if post.quote_post_id:
        q = post.quote_post
        if not q or q.deleted_at:
            return {"type": "deleted"}
        return {"type": "post", "post": {
            "id": q.id, "content": q.content, "created_at": q.created_at.isoformat(),
            "author": _mini_user(q.author), "song": _song_mini(q.song),
        }}
    return None


def _post_dict(post: WallPost, viewer: Optional[User]) -> dict:
    song = _song_mini(post.song)
    viewer_id = viewer.id if viewer else None
    return {
        "id": post.id,
        "content": post.content,
        "created_at": post.created_at.isoformat(),
        "author": _mini_user(post.author),
        "wall_owner": _mini_user(post.wall_owner),
        "song": song,
        "mentions": [_mini_user(m.mentioned_user) for m in post.mentions],
        "quote": _quote_dict(post),
        "is_clip": bool(post.is_clip) and song is not None,
        "can_delete": viewer_id in (post.author_id, post.wall_owner_id),
    }


def _load_posts_query(db: Session):
    return db.query(WallPost).options(
        joinedload(WallPost.author),
        joinedload(WallPost.wall_owner),
        joinedload(WallPost.song),
        joinedload(WallPost.mentions).joinedload(PostMention.mentioned_user),
        joinedload(WallPost.quote_post).joinedload(WallPost.author),
        joinedload(WallPost.quote_post).joinedload(WallPost.song),
        joinedload(WallPost.quote_song).joinedload(Song.user),
    )


@router.get("/users/{user_id}/wall")
def get_wall(
    user_id: str,
    before: Optional[datetime] = Query(None, description="Cursor: created_at of the last post seen"),
    limit: int = Query(20, ge=1, le=50),
    current_user: Optional[User] = Depends(get_optional_user),
    db: Session = Depends(get_db),
):
    owner = db.query(User).filter(User.id == user_id).first()
    if not owner:
        raise HTTPException(status_code=404, detail="User not found")
    if not can_view_profile(current_user, owner):
        raise HTTPException(status_code=403, detail="This profile is private")
    hidden = hidden_user_ids(db, current_user.id if current_user else None)
    if user_id in hidden:
        return {"items": [], "has_more": False, "next_before": None, "can_post": False}

    q = _load_posts_query(db).filter(WallPost.wall_owner_id == user_id, WallPost.deleted_at.is_(None))
    if hidden:
        q = q.filter(WallPost.author_id.notin_(hidden))
    if before is not None:
        q = q.filter(WallPost.created_at < before)
    posts = q.order_by(WallPost.created_at.desc()).limit(limit + 1).all()

    has_more = len(posts) > limit
    posts = posts[:limit]
    from api.routes.social import social_info  # social imports nothing from wall; keep it lazy anyway
    social = social_info(db, [("post", p.id) for p in posts], current_user)
    items = []
    for p in posts:
        d = _post_dict(p, current_user)
        d["social"] = {"target_type": "post", "target_id": p.id, **social.get(("post", p.id), {"comment_count": 0})}
        items.append(d)
    # ❤️ on a post with a song likes the song, so the songs need their counts too
    from api.routes.likes import like_info
    songs = []
    for d in items:
        q = d.get("quote") or {}
        for s in (d.get("song"), q.get("song") if q.get("type") == "song" else None,
                  (q.get("post") or {}).get("song") if q.get("type") == "post" else None):
            if s:
                songs.append(s)
    info = like_info(db, [s["id"] for s in songs], current_user)
    for s in songs:
        s["like_count"], s["liked"] = info.get(s["id"], (0, False))
    return {
        "items": items,
        "has_more": has_more,
        "next_before": posts[-1].created_at.isoformat() if has_more and posts else None,
        "can_post": bool(current_user) and (
            current_user.id == user_id or current_user.id in _friend_ids(db, user_id)
        ),
    }


def _notify_post(db: Session, post: WallPost, me: User) -> None:
    """Tell the wall's owner, the people mentioned and whoever was quoted; each of them once."""
    quoted = post.quote_song.user_id if post.quote_song else post.quote_post.author_id if post.quote_post else None
    receivers = {}
    for user_id, kind in [(post.wall_owner_id, "wall_post"),
                          *[(m.mentioned_user_id, "mention") for m in post.mentions],
                          (quoted, "quote")]:
        if user_id and user_id != me.id:
            receivers.setdefault(user_id, kind)
    blocked = hidden_user_ids(db, me.id) if receivers else set()
    text = post.content or (post.song.title if post.song and post.song.title else "Music Studio AI")
    text = text if len(text) <= 120 else text[:117] + "..."
    for user_id, kind in receivers.items():
        if user_id not in blocked:
            # type "comment": every app version opens the post for it
            notify(db, user_id, kind, {"type": "comment", "target_type": "post", "target_id": post.id, "user_id": me.id},
                   name=_display(me), text=text)


@router.post("/users/{user_id}/wall", status_code=201)
def create_post(
    user_id: str,
    req: CreatePostRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    owner = db.query(User).filter(User.id == user_id).first()
    if not owner:
        raise HTTPException(status_code=404, detail="User not found")

    if user_id in hidden_user_ids(db, current_user.id):
        raise HTTPException(status_code=403, detail="Blocked")
    my_friends = _friend_ids(db, current_user.id)
    if current_user.id != user_id and user_id not in my_friends:
        raise HTTPException(status_code=403, detail="Only friends can post on this wall")

    content = (req.content or "").strip() or None
    if not content and not req.song_id and not req.quote_post_id and not req.quote_song_id:
        raise HTTPException(status_code=400, detail="Write something or share a song")
    if req.quote_post_id and not db.query(WallPost).filter(
            WallPost.id == req.quote_post_id, WallPost.deleted_at.is_(None)).first():
        raise HTTPException(status_code=404, detail="Post not found")
    if req.quote_song_id and not db.query(Song).filter(
            Song.id == req.quote_song_id, (Song.is_public == True) | (Song.user_id == current_user.id)).first():
        raise HTTPException(status_code=404, detail="Song not found")

    if req.is_clip and not req.song_id:
        raise HTTPException(status_code=400, detail="A clip needs a song")
    if req.song_id:
        # A clip may use any public song (you made a clip of a friend's song)
        mine_or_public = (Song.user_id == current_user.id) | (Song.is_public == True) if req.is_clip \
            else (Song.user_id == current_user.id)
        song = db.query(Song).filter(Song.id == req.song_id, mine_or_public).first()
        if not song:
            raise HTTPException(status_code=404, detail="Song not found or not yours")

    mention_ids = list(dict.fromkeys(req.mention_ids))
    if mention_ids:
        found = {uid for (uid,) in db.query(User.id).filter(User.id.in_(mention_ids))}
        if len(found) != len(mention_ids):
            raise HTTPException(status_code=400, detail="Mentioned user not found")

    post = WallPost(
        wall_owner_id=user_id,
        author_id=current_user.id,
        content=content,
        song_id=req.song_id,
        quote_post_id=req.quote_post_id,
        quote_song_id=req.quote_song_id,
        is_clip=req.is_clip,
    )
    post.mentions = [PostMention(mentioned_user_id=m) for m in mention_ids]
    db.add(post)
    db.commit()

    post = _load_posts_query(db).filter(WallPost.id == post.id).first()
    _notify_post(db, post, current_user)
    return _post_dict(post, current_user)


@router.delete("/wall/{post_id}")
def delete_post(
    post_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    post = db.query(WallPost).filter(WallPost.id == post_id, WallPost.deleted_at.is_(None)).first()
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    if current_user.id not in (post.author_id, post.wall_owner_id):
        raise HTTPException(status_code=403, detail="Only the author or the wall owner can delete this")

    post.deleted_at = datetime.utcnow()
    db.commit()
    return {"message": "Post deleted"}

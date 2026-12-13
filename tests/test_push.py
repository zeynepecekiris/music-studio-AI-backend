"""
Who gets a push for what. The Expo service itself is faked: we look at the
messages that would be sent. Run: python -m pytest tests
"""
import time

import pytest
from fastapi.testclient import TestClient

from app.main import app
from db.base import SessionLocal
from db.models import Conversation, Friendship, FriendshipStatus, PushToken, Song, User, UserBlock
from services import push
from services.auth_service import get_current_user, get_optional_user

client = TestClient(app)


def add(*rows):
    db = SessionLocal()
    for r in rows:
        db.add(r)
    db.commit()
    db.close()


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(push, "_send", lambda messages: out.extend(messages))
    push._recent.clear()

    def wait(n):
        end = time.time() + 2
        while len(out) < n and time.time() < end:
            time.sleep(0.01)
        time.sleep(0.05)  # anything extra would arrive now
        return out
    return wait


@pytest.fixture
def people():
    """(a, b, act): two friends with a phone each; act(x) makes the next requests come from x."""
    n = str(time.time_ns())
    a, b = f"a{n}", f"b{n}"
    add(*[User(id=i, username=i, display_name=i[0].upper(), email=f"{i}@example.com", hashed_password="x") for i in (a, b)])
    add(PushToken(token=f"tok-{a}", user_id=a, language="tr"), PushToken(token=f"tok-{b}", user_id=b, language="tr"),
        Friendship(requester_id=a, addressee_id=b, status=FriendshipStatus.accepted),
        Song(id=f"s{n}", user_id=b, title="Şarkı", audio_url="/x.mp3", is_public=True))

    def act(user_id):
        db = SessionLocal()
        u = db.query(User).filter(User.id == user_id).first()
        db.expunge(u)
        db.close()
        app.dependency_overrides[get_current_user] = lambda: u
        app.dependency_overrides[get_optional_user] = lambda: u
    act(a)
    yield a, b, act, f"s{n}"
    app.dependency_overrides.clear()


def test_song_like_once(people, sent):
    a, b, act, song = people
    assert client.post(f"/songs/{song}/like").status_code == 200
    client.delete(f"/songs/{song}/like")
    client.post(f"/songs/{song}/like")  # on and off again: still one push
    got = sent(1)
    assert [m["to"] for m in got] == [f"tok-{b}"]
    assert got[0]["title"] == "A" and "şarkını" in got[0]["body"].lower()
    assert got[0]["data"]["target_type"] == "song" and got[0]["data"]["target_id"] == song


def test_own_song_like_is_silent(people, sent):
    a, b, act, song = people
    act(b)
    client.post(f"/songs/{song}/like")
    assert sent(0) == []


def test_blocked_like_is_silent(people, sent):
    a, b, act, song = people
    add(UserBlock(blocker_id=b, blocked_id=a))
    client.post(f"/songs/{song}/like")
    assert sent(0) == []


def test_wall_post_and_mention(people, sent):
    a, b, act, song = people
    # written on b's wall AND mentioning b: one push, not two
    r = client.post(f"/users/{b}/wall", json={"content": "selam", "mention_ids": [b]})
    assert r.status_code == 201, r.text
    got = sent(1)
    assert [m["to"] for m in got] == [f"tok-{b}"] and got[0]["body"] == "selam"
    assert got[0]["data"]["target_id"] == r.json()["id"]


def test_mention_on_own_wall(people, sent):
    a, b, act, song = people
    client.post(f"/users/{a}/wall", json={"content": "bak", "mention_ids": [b]})
    assert [m["to"] for m in sent(1)] == [f"tok-{b}"]


def test_quote(people, sent):
    a, b, act, song = people
    client.post(f"/users/{a}/wall", json={"content": "süper", "quote_song_id": song})
    assert [m["to"] for m in sent(1)] == [f"tok-{b}"]


def test_plain_post_is_silent(people, sent):
    a, b, act, song = people
    client.post(f"/users/{a}/wall", json={"content": "merhaba"})
    assert sent(0) == []


def test_friend_request_and_accept(people, sent):
    a, b, act, song = people
    db = SessionLocal(); db.query(Friendship).filter(Friendship.requester_id == a).delete(); db.commit(); db.close()
    fid = client.post(f"/friends/request?addressee_id={b}").json()["friendship_id"]
    act(b)
    client.post(f"/friends/{fid}/accept")
    assert sorted(m["to"] for m in sent(2)) == [f"tok-{a}", f"tok-{b}"]


def test_message_is_pushed_even_if_the_chat_socket_is_still_open(people, sent):
    """A phone that left the app keeps its socket for a while: the message must still ring."""
    from api.routes.ws import manager
    a, b, act, song = people
    cid = client.post(f"/conversations/with/{b}").json()
    cid = cid.get("id") or cid.get("conversation_id")
    manager.connect(cid, b, object())
    r = client.post(f"/conversations/{cid}/messages", json={"content": "naber"})
    assert r.status_code < 300, r.text
    got = sent(1)
    assert [m["to"] for m in got] == [f"tok-{b}"] and got[0]["body"] == "naber"


def test_every_kind_has_every_language():
    langs = set(push.TEXTS["friend_request"])
    assert all(set(v) == langs for v in push.TEXTS.values()) and set(push.SOUNDS) == set(push.TEXTS)

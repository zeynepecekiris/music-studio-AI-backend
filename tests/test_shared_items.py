"""Sending a feed item to a friend. Run: python -m pytest tests"""
import json
from datetime import datetime, timedelta

from db.base import SessionLocal
from db.models import Activity, MusicStory, UserBlock, WallPost
from tests.test_push import add, client, people, sent  # noqa: F401 (fixtures)


def chat(b):
    return client.post(f"/conversations/with/{b}").json()["conversation_id"]


def share(cid, type_, id_):
    return client.post(f"/conversations/{cid}/messages", json={"shared_type": type_, "shared_id": id_})


def last(cid):
    return client.get(f"/conversations/{cid}/messages").json()["items"][-1]


def test_post(people, sent):
    a, b, act, song = people
    add(WallPost(id=f"p{a}", wall_owner_id=b, author_id=b, content="selam dünya", song_id=song))
    cid = chat(b)
    r = share(cid, "post", f"p{a}")
    assert r.status_code == 200, r.text
    got = sent(1)
    assert [m["to"] for m in got] == [f"tok-{b}"] and "gönderi" in got[0]["body"]
    act(b)
    m = last(cid)
    assert m["shared"]["available"] and m["shared"]["text"] == "selam dünya" and m["shared"]["author"]["id"] == b
    # what an app without this feature shows
    assert m["content"] == "📌 B: selam dünya" and m["song"]["id"] == song
    assert client.get("/conversations").json()[0]["last_message"]["shared"]["id"] == f"p{a}"

    db = SessionLocal(); db.query(WallPost).filter(WallPost.id == f"p{a}").update({"deleted_at": datetime.utcnow()}); db.commit(); db.close()
    assert last(cid)["shared"] == {"type": "post", "id": f"p{a}", "available": False}
    assert share(cid, "post", f"p{a}").status_code == 404


def test_quoted_words_keep_their_author(people, sent):
    a, b, act, song = people
    add(WallPost(id=f"o{a}", wall_owner_id=b, author_id=b, content="asıl söz"))
    add(WallPost(id=f"r{a}", wall_owner_id=a, author_id=a, quote_post_id=f"o{a}"))
    item = share(chat(b), "post", f"r{a}").json()["shared"]
    assert item["author"]["id"] == a and item["text"] is None
    assert item["quote"]["author"]["id"] == b and item["quote"]["text"] == "asıl söz"


def test_story_until_it_expires(people, sent):
    a, b, act, song = people
    add(MusicStory(id=f"st{a}", user_id=b, song_id=song, caption="klip"))
    cid = chat(b)
    assert share(cid, "story", f"st{a}").json()["shared"]["song"]["id"] == song
    db = SessionLocal()
    db.query(MusicStory).filter(MusicStory.id == f"st{a}").update({"expires_at": datetime.utcnow() - timedelta(minutes=1)})
    db.commit(); db.close()
    assert last(cid)["shared"]["available"] is False


def test_profile_change(people, sent):
    a, b, act, song = people
    add(Activity(id=f"ac{a}", actor_id=b, kind="bio", data={"bio": "müzik"}))
    m = share(chat(b), "activity", f"ac{a}").json()
    assert m["shared"]["kind"] == "bio" and m["shared"]["text"] == "müzik"


def test_receiver_who_blocked_the_author_sees_nothing_of_it(people, sent):
    a, b, act, song = people
    third = f"c{a}"
    from db.models import User
    add(User(id=third, username=third, email=f"{third}@example.com", hashed_password="x"))
    add(WallPost(id=f"q{a}", wall_owner_id=third, author_id=third, content="gizli"), UserBlock(blocker_id=b, blocked_id=third))
    cid = chat(b)
    assert share(cid, "post", f"q{a}").json()["shared"]["available"] is True
    act(b)
    assert "gizli" not in json.dumps(last(cid), ensure_ascii=False)


def test_nonsense_is_refused(people, sent):
    a, b, act, song = people
    cid = chat(b)
    assert share(cid, "user", b).status_code == 400
    assert share(cid, "post", "yok").status_code == 404
    assert client.post(f"/conversations/{cid}/messages", json={}).status_code == 400


def test_text_and_song_still_work_and_arrive_live(people, sent):
    from api.routes.ws import manager
    a, b, act, song = people
    cid = chat(b)
    live = []

    class Socket:
        async def send_text(self, payload):
            live.append(json.loads(payload))
    manager.connect(cid, b, Socket())
    assert client.post(f"/conversations/{cid}/messages", json={"content": "naber"}).json()["content"] == "naber"
    assert client.post(f"/conversations/{cid}/messages", json={"song_id": song}).json()["song"]["id"] == song
    assert [m["content"] for m in live] == ["naber", None] and "shared" not in live[0]

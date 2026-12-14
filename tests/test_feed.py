"""What the Keşfet feed sends for each card."""
from db.base import SessionLocal
from db.models import Song, WallPost
from tests.test_push import add, client, people  # noqa: F401 (fixture)


def test_songs_in_posts_and_quotes_carry_their_lyrics(people):
    a, b, act, song = people
    db = SessionLocal(); db.query(Song).filter(Song.id == song).update({"lyrics": "la la"}); db.commit(); db.close()
    add(WallPost(id=f"fp{a}", wall_owner_id=b, author_id=b, content="x", song_id=song),
        WallPost(id=f"fq{a}", wall_owner_id=b, author_id=b, content="y", quote_song_id=song))
    posts = {i["post"]["id"]: i["post"] for i in client.get("/posts/feed").json()["items"] if i["type"] == "post"}
    assert posts[f"fp{a}"]["song"]["lyrics"] == "la la"
    assert posts[f"fq{a}"]["quote"]["song"]["lyrics"] == "la la"

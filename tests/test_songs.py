"""
Song sync (karaoke + levels), canvas videos and song credits, end to end against
a throwaway SQLite database. ffmpeg is real; ElevenLabs, RevenueCat and fal are faked.

Run from the repo root:  python -m pytest tests
"""
import asyncio
import os
import subprocess
import time
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import app
from db.base import SessionLocal
from db.models import Song, SongCanvas, SongGeneration, SongSync, User
from services import entitlements, song_canvas, song_sync
from services.auth_service import get_current_user, get_optional_user
from services.elevenlabs_service import elevenlabs_service
from services.fal_video_service import fal_video_service
from services.media import ffmpeg_path

client = TestClient(app)
TMP = os.path.dirname(os.environ["UPLOAD_DIR"])  # set in conftest.py
NEW_APP = {"X-Client-Features": "song-credits"}  # apps from 1.1.3 on; see song_credits.client_counts
LYRICS = "[Verse 1]\nIşık söner gece biter\nYollar uzun kalbim yorgun\n\n[Chorus]\nGel yanıma"
WORDS = [{"word": w, "start_ms": 1000 + i * 400, "end_ms": 1300 + i * 400}
         for i, w in enumerate("[Verse 1] Işık söner gece biter Yollar uzun kalbim yorgun [Chorus] Gel yanıma".split())]


def ff(*args):
    return subprocess.run([ffmpeg_path(), "-v", "error", "-y", *args], check=True, capture_output=True).stdout


@pytest.fixture(scope="session")
def mp3():
    # A 60 Hz thump for half a second, silence for half a second
    return ff("-f", "lavfi", "-i", "aevalsrc='0.8*sin(2*PI*60*t)*lt(mod(t,1),0.5)':s=44100:d=8", "-f", "mp3", "pipe:1")


@pytest.fixture
def user():
    db = SessionLocal()
    n = str(time.time_ns())
    u = User(id=n, username=n, email=f"{n}@example.com", hashed_password="x")
    db.add(u); db.commit(); db.refresh(u); db.expunge(u); db.close()

    def me():
        return u
    app.dependency_overrides[get_current_user] = me
    app.dependency_overrides[get_optional_user] = me
    yield u
    app.dependency_overrides.clear()


def add_song(user, mp3, **kw):
    sid = str(time.time_ns())
    os.makedirs(f"{TMP}/uploads/music", exist_ok=True)
    with open(f"{TMP}/uploads/music/{sid}.mp3", "wb") as f:
        f.write(mp3)
    db = SessionLocal()
    db.add(Song(id=sid, user_id=user.id, title="T", audio_url=f"/music/{sid}.mp3", genre="rock", **kw))
    db.commit(); db.close()
    return sid


def be_pro(monkeypatch, plan="weekly", pro=True):
    async def sub(email, fresh=False):
        now = datetime.utcnow()
        return entitlements.Subscription(plan, "p", now - timedelta(days=1), now + timedelta(days=6)) if pro else None
    monkeypatch.setattr(entitlements, "get_subscription", sub)


def wait(url, done=("ready", "failed")):
    for _ in range(200):
        d = client.get(url).json()
        if d["status"] in done:
            return d
        time.sleep(.05)
    raise AssertionError(f"still {d}")


def test_lines_follow_the_lyrics():
    lines = song_sync.to_lines(song_sync.clean_words(WORDS), LYRICS)
    assert [" ".join(w[0] for w in l["w"]) for l in lines] == \
        ["Işık söner gece biter", "Yollar uzun kalbim yorgun", "Gel yanıma"]
    assert lines[0]["s"] == lines[0]["w"][0][1]


def test_one_long_line_is_split_at_punctuation():
    lines = song_sync.lyric_lines("[Verse 1] Onu gördüm karşımda, yüreğim titredi bir an, Dedim ki işte bu [Chorus] Gel")
    assert [" ".join(l) for l in lines] == \
        ["Onu gördüm karşımda,", "yüreğim titredi bir an,", "Dedim ki işte bu", "Gel"]


def test_squashed_alignment_is_rejected():
    assert not song_sync.plausible([["a", i * 10, i * 10 + 5] for i in range(50)])
    assert song_sync.plausible([["a", i * 400, i * 400 + 300] for i in range(50)])


def test_levels_follow_the_beat(mp3):
    lv = song_sync.levels_of(mp3)
    low = [song_sync.DIGITS.index(c) for c in lv["bands"][0]]
    assert 94 <= len(low) <= 98
    assert min(low[2 + 12 * s] for s in range(1, 7)) > 25   # in the thump
    assert max(low[9 + 12 * s] for s in range(1, 7)) < 6    # in the silence


def test_old_song_is_analysed_on_first_listen(user, mp3, monkeypatch):
    monkeypatch.setattr(song_sync, "_align", lambda audio, lyrics: song_sync.clean_words(WORDS))
    sid = add_song(user, mp3, lyrics=LYRICS)
    assert client.get(f"/songs/{sid}/sync").json()["status"] == "processing"
    d = wait(f"/songs/{sid}/sync")
    assert d["status"] == "ready" and len(d["lines"]) == 3 and len(d["levels"]["bands"]) == 3


def test_alignment_failure_keeps_levels(user, mp3, monkeypatch):
    def boom(*a):
        raise RuntimeError("down")
    monkeypatch.setattr(song_sync, "_align", boom)
    d = wait(f"/songs/{add_song(user, mp3, lyrics=LYRICS)}/sync")
    assert d["status"] == "ready" and d["lines"] is None and d["levels"]


def fake_compose(monkeypatch, mp3):
    class R:
        audio, json = mp3, {"words_timestamps": WORDS}

    async def compose(**kw):
        assert kw["with_timestamps"] is True
        return R
    monkeypatch.setattr(elevenlabs_service.client.music, "compose_detailed", compose, raising=False)


BODY = {"lyrics": LYRICS, "story": "s", "theme": "hope", "genre": "rock", "voice_gender": "male", "mood": "happy",
        "instruments": ["guitar"], "duration": 45, "language": "tr"}


@pytest.mark.parametrize("path", ["/api/music/generate", "/songs/generate"])
def test_free_song_then_paywall(user, mp3, monkeypatch, path):
    be_pro(monkeypatch, pro=False)
    monkeypatch.setattr(entitlements, "set_attributes_later", lambda *a: None)
    fake_compose(monkeypatch, mp3)
    r = client.post(path, json=BODY, headers=NEW_APP)
    assert r.status_code == 200, r.text
    assert r.json()["duration"] == 30 and "words_timestamps" not in r.json()
    d = wait(f"/songs/{r.json()['id']}/sync")
    assert len(d["lines"]) == 3
    r = client.post(path, json=BODY, headers=NEW_APP)
    assert r.status_code == 402 and r.json()["detail"]["reason"] == "free_used"


@pytest.mark.parametrize("path", ["/api/music/generate", "/songs/generate"])
def test_failed_song_gives_the_credit_back(user, monkeypatch, path):
    be_pro(monkeypatch, pro=False)

    async def boom(**kw):
        raise RuntimeError("down")
    monkeypatch.setattr(elevenlabs_service.client.music, "compose_detailed", boom, raising=False)
    assert client.post(path, json=BODY, headers=NEW_APP).status_code == 500
    db = SessionLocal()
    assert db.query(SongGeneration).filter(SongGeneration.user_id == user.id).count() == 0
    db.close()


def test_pro_song_quota(user, mp3, monkeypatch):
    be_pro(monkeypatch)
    fake_compose(monkeypatch, mp3)
    db = SessionLocal()
    db.add_all(SongGeneration(user_id=user.id, kind="pro", plan="weekly", duration=30) for _ in range(6))
    db.commit(); db.close()
    assert client.post("/api/music/generate", json=BODY, headers=NEW_APP).json()["duration"] == 45
    r = client.post("/api/music/generate", json=BODY, headers=NEW_APP)
    assert r.status_code == 402 and r.json()["detail"]["reason"] == "quota"


@pytest.mark.parametrize("path", ["/api/music/generate", "/songs/generate"])
def test_old_app_is_not_counted(user, mp3, monkeypatch, path):
    """1.1.2 can't handle "no credits left": without the header nothing changes for it."""
    be_pro(monkeypatch, pro=False)
    fake_compose(monkeypatch, mp3)
    for _ in range(2):
        r = client.post(path, json=BODY)
        assert r.status_code == 200 and r.json()["duration"] == 45
    db = SessionLocal()
    assert db.query(SongGeneration).filter(SongGeneration.user_id == user.id).count() == 0
    db.close()
    q = client.get("/api/music/quota").json()
    assert q["enforced"] is False and q["free_song_available"] is False


def test_quota_shows_the_free_song(user, mp3, monkeypatch):
    be_pro(monkeypatch, pro=False)
    monkeypatch.setattr(entitlements, "set_attributes_later", lambda *a: None)
    fake_compose(monkeypatch, mp3)
    q = client.get("/api/music/quota", headers=NEW_APP).json()
    assert q["enforced"] and q["free_song_available"] and q["free_song_seconds"] == 30
    assert client.post("/api/music/generate", json=BODY, headers=NEW_APP).status_code == 200
    assert client.get("/api/music/quota", headers=NEW_APP).json()["free_song_available"] is False


@pytest.fixture
def fal(monkeypatch):
    video = f"{TMP}/uploads/kling.mp4"
    os.makedirs(os.path.dirname(video), exist_ok=True)
    ff("-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30:d=5", "-pix_fmt", "yuv420p", video)
    monkeypatch.setattr(fal_video_service, "text_to_video", lambda prompt: "/kling.mp4")
    monkeypatch.setattr(song_canvas, "_check_safe", lambda text: None)


def test_canvas(user, mp3, fal, monkeypatch):
    be_pro(monkeypatch)
    sid = add_song(user, mp3, lyrics=LYRICS)
    r = client.post(f"/songs/{sid}/canvas", json={"idea": "mor bir okyanus"})
    assert r.status_code == 200 and r.json()["status"] == "processing"
    d = wait(f"/songs/{sid}/canvas")
    assert d["status"] == "ready"
    path = TMP + "/uploads" + d["canvas_url"]
    info = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height,nb_frames", "-of", "csv=p=0", path],
                          capture_output=True, text=True).stdout.strip()
    w, h, frames = map(int, info.split(","))
    assert (w, h) == (960, 596) and 101 <= frames <= 104  # 4.3 s at 24 fps
    song = client.get(f"/users/{user.id}/songs").json()["items"][0]
    assert song["canvas_url"] == d["canvas_url"] and song["canvas_poster_url"]
    assert client.delete(f"/songs/{sid}/canvas").json()["canvas_url"] is None


def test_canvas_quota_and_failed_ones_are_free(user, mp3, fal, monkeypatch):
    be_pro(monkeypatch)
    sid = add_song(user, mp3)
    db = SessionLocal()
    db.add_all([SongCanvas(song_id=sid, user_id=user.id, status=s) for s in ("ready", "failed", "failed", "ready")])
    db.commit(); db.close()
    assert client.get("/canvas/quota").json()["remaining"] == 0
    r = client.post(f"/songs/{sid}/canvas", json={})
    assert r.status_code == 429 and r.json()["detail"]["code"] == "CANVAS_QUOTA"


def test_canvas_needs_pro_and_your_own_song(user, mp3, fal, monkeypatch):
    be_pro(monkeypatch, pro=False)
    sid = add_song(user, mp3)
    assert client.post(f"/songs/{sid}/canvas", json={}).status_code == 402
    assert client.post("/songs/nope/canvas", json={}).status_code == 404


def test_canvas_is_off_without_subscription_checks(user, mp3, fal, monkeypatch):
    monkeypatch.setattr(entitlements, "enabled", lambda: False)
    sid = add_song(user, mp3)
    assert client.get("/canvas/quota").json()["enabled"] is False
    assert client.post(f"/songs/{sid}/canvas", json={}).status_code == 503


def test_unsafe_prompt_makes_no_video(user, mp3, fal, monkeypatch):
    be_pro(monkeypatch)

    def unsafe(text):
        raise song_canvas.UnsafePrompt()
    monkeypatch.setattr(song_canvas, "_check_safe", unsafe)
    sid = add_song(user, mp3)
    client.post(f"/songs/{sid}/canvas", json={"idea": "x"})
    assert wait(f"/songs/{sid}/canvas")["status"] == "failed"
    assert client.get("/canvas/quota").json()["remaining"] == 2

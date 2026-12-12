"""
What the app needs to move with a song, worked out once per song and stored in
song_sync:

- lines:  the sung words with their real times, grouped into karaoke lines.
          New songs get the word times from ElevenLabs when they are made;
          older ones are aligned with their lyrics (forced alignment).
- levels: loudness of the low / mid / high range 12 times a second, so the
          equalizer moves with the music.

Runs on a background thread; the app polls GET /songs/{id}/sync.
"""
import difflib
import logging
import re
import subprocess
import threading
import unicodedata
from datetime import datetime, timedelta
from typing import List, Optional

import httpx

from config.settings import settings
from db.base import SessionLocal
from db.models import Song, SongSync
from services.media import ffmpeg_path, media_bytes

log = logging.getLogger(__name__)

ALIGN_URL = "https://api.elevenlabs.io/v1/forced-alignment"
RATE = 16000
FPS = 12
BANDS = [(30, 200), (200, 2000), (2000, 8000)]   # Hz: bass/drums, voice, cymbals
DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"  # one character per level, 0..35
STALE = timedelta(minutes=10)                    # a job lost to a restart
RETRY_FAILED = timedelta(days=1)
MAX_WORDS = 8                                    # per karaoke line
GAP_MS = 900                                     # a pause this long starts a new line

TAG_RE = re.compile(r"\[[^\]]*\]|\((?:verse|chorus|bridge|intro|outro|hook|nakarat)[^)]*\)", re.I)
HEADING_RE = re.compile(
    r"^\s*(?:verse|chorus|pre-chorus|bridge|intro|outro|hook|nakarat|kıta|köprü)\b[\s\d]*:?\s*$", re.I)


# ---- lyrics ----

def lyric_lines(lyrics: Optional[str]) -> List[List[str]]:
    """
    The sung lines as word lists, without section tags. The app sends lyrics as
    one long line, so long lines are also split at their punctuation.
    """
    out = []
    for line in TAG_RE.sub("\n", lyrics or "").split("\n"):
        if HEADING_RE.match(line):
            continue
        parts = re.split(r"(?<=[,.;!?،。，！？])\s+", line) if len(line.split()) > MAX_WORDS else [line]
        out += [p.split() for p in parts if p.split()]
    return out


def _norm(word: str) -> str:
    w = unicodedata.normalize("NFKD", word.replace("ı", "i").replace("I", "i")).lower()
    return "".join(c for c in w if c.isalnum())


def clean_words(raw) -> List[list]:
    """ElevenLabs word timestamps -> [[word, start_ms, end_ms], ...] in order, no tags."""
    words, in_tag = [], False
    for w in raw or []:
        text = str(w.get("word", w.get("text", "")) or "").strip()
        start = w.get("start_ms", w.get("startMs"))
        end = w.get("end_ms", w.get("endMs"))
        if start is None and w.get("start") is not None:  # forced alignment answers in seconds
            start, end = w["start"] * 1000, w["end"] * 1000
        if text.startswith("["):
            in_tag = True
        skip = in_tag or not _norm(text) or start is None or end is None
        if text.endswith("]"):
            in_tag = False
        if not skip:
            words.append([text, int(start), max(int(end), int(start))])
    return sorted(words, key=lambda w: w[1])


def to_lines(words: List[list], lyrics: Optional[str]) -> List[dict]:
    """Group timed words into lines: where the lyrics break, at pauses, and when a line gets long."""
    written, ends = [], set()
    for line in lyric_lines(lyrics):
        written += [_norm(w) for w in line]
        ends.add(len(written) - 1)
    breaks = set()
    match = difflib.SequenceMatcher(None, written, [_norm(w[0]) for w in words], autojunk=False)
    for a, b, size in match.get_matching_blocks():
        breaks |= {b + i for i in range(size) if a + i in ends}

    groups, cur = [], []
    for i, w in enumerate(words):
        if cur and w[1] - cur[-1][2] > GAP_MS:
            groups.append(cur)
            cur = []
        cur.append(w)
        if i in breaks:
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)

    lines = []
    for g in groups:
        parts = -(-len(g) // MAX_WORDS)
        per = -(-len(g) // parts)
        for i in range(0, len(g), per):
            chunk = g[i:i + per]
            lines.append({"s": chunk[0][1], "e": chunk[-1][2], "w": chunk})
    return lines


def _align(audio: bytes, lyrics: str) -> Optional[List[list]]:
    """Times for a song made before word timestamps were stored."""
    text = "\n".join(" ".join(line) for line in lyric_lines(lyrics))
    if not text or not settings.ELEVENLABS_API_KEY:
        return None
    with httpx.Client(timeout=180) as c:
        r = c.post(ALIGN_URL, headers={"xi-api-key": settings.ELEVENLABS_API_KEY},
                   files={"file": ("song.mp3", audio, "audio/mpeg")}, data={"text": text})
    if r.status_code >= 400:
        raise RuntimeError(f"ElevenLabs alignment {r.status_code}: {r.text[:200]}")
    words = clean_words(r.json().get("words"))
    return words if plausible(words) else None


def plausible(words: List[list]) -> bool:
    """
    Alignment forces ALL the lyrics onto the audio. A short song often sings only
    part of them; the rest then piles up in no time. Such a result is worse than
    the app's own estimate, so it is thrown away.
    """
    if len(words) < 3:
        return False
    squashed = sum(1 for w in words if w[2] - w[1] < 60)
    seconds = (words[-1][2] - words[0][1]) / 1000
    return squashed / len(words) < 0.15 and seconds > 0 and len(words) / seconds < 5.5


# ---- levels ----

def levels_of(audio: bytes) -> dict:
    """Loudness per band, FPS times a second, each band scaled to its own loud parts."""
    import numpy as np

    pcm = subprocess.run(
        [ffmpeg_path(), "-v", "error", "-i", "pipe:0", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "pipe:1"],
        input=audio, capture_output=True, check=True, timeout=120).stdout
    x = np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768
    size = 2048
    hop = RATE / FPS
    n = int(len(x) / hop)
    if n < 2:
        raise RuntimeError("audio too short")
    x = np.pad(x, (size // 2, size))
    window = np.hanning(size).astype("float32")
    freqs = np.fft.rfftfreq(size, 1 / RATE)
    masks = [(freqs >= lo) & (freqs < hi) for lo, hi in BANDS]
    power = np.empty((len(BANDS), n), dtype="float32")
    for i in range(n):
        at = int(i * hop)
        spectrum = np.abs(np.fft.rfft(x[at:at + size] * window)) ** 2
        for b, mask in enumerate(masks):
            power[b, i] = np.sqrt(spectrum[mask].mean())
    bands = []
    for row in power:
        quiet, loud = np.percentile(row, 8), np.percentile(row, 97)
        span = loud - quiet
        # A steady or silent band has no movement to show
        scaled = np.clip((row - quiet) / span, 0, 1) if span > 1e-4 else np.zeros_like(row)
        bands.append("".join(DIGITS[int(round(float(v) * 35))] for v in scaled))
    return {"fps": FPS, "bands": bands}


# ---- jobs ----

def to_dict(row: Optional[SongSync]) -> dict:
    if not row:
        return {"status": "processing", "lines": None, "levels": None}
    return {"status": row.status, "lines": row.lines, "levels": row.levels}


def needs_work(row: Optional[SongSync]) -> bool:
    if not row:
        return True
    age = datetime.utcnow() - row.updated_at
    return (row.status == "processing" and age > STALE) or (row.status == "failed" and age > RETRY_FAILED)


def start(db, song: Song, raw_words=None) -> Optional[SongSync]:
    """Claim the song and analyse it in the background. None if someone else just did."""
    lines = to_lines(clean_words(raw_words), song.lyrics) if raw_words else None
    row = db.query(SongSync).filter(SongSync.song_id == song.id).with_for_update().first()
    if row and not needs_work(row):
        db.rollback()
        return None
    if row:
        row.status, row.updated_at = "processing", datetime.utcnow()
        row.lines = lines or row.lines
    else:
        row = SongSync(song_id=song.id, status="processing", lines=lines or None)
        db.add(row)
    try:
        db.commit()
    except Exception:  # two listeners at once: the other one has it
        db.rollback()
        return None
    threading.Thread(target=_run, args=(song.id,), daemon=True).start()
    return row


def _run(song_id: str) -> None:
    db = SessionLocal()
    try:
        song = db.query(Song).filter(Song.id == song_id).first()
        row = db.query(SongSync).filter(SongSync.song_id == song_id).first()
        if not song or not row:
            return
        audio = media_bytes(song.audio_url)
        row.levels = levels_of(audio)
        if not row.lines and song.lyrics:
            try:
                words = _align(audio, song.lyrics)
                row.lines = to_lines(words, song.lyrics) if words else None
            except Exception:  # the levels are still worth keeping
                log.exception("sync: alignment failed for %s", song_id)
        row.status, row.updated_at = "ready", datetime.utcnow()
        db.commit()
    except Exception:
        log.exception("sync: analysis failed for %s", song_id)
        db.rollback()
        db.query(SongSync).filter(SongSync.song_id == song_id).update(
            {"status": "failed", "updated_at": datetime.utcnow()})
        db.commit()
    finally:
        db.close()

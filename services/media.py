"""ffmpeg access and reading stored media files."""
import os
import shutil

import httpx

from config.settings import settings


def ffmpeg_path() -> str:
    """The system ffmpeg, or the one bundled with imageio-ffmpeg (Heroku has none by default)."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def media_bytes(url: str) -> bytes:
    if url.startswith("/"):  # local dev storage
        with open(os.path.join(settings.UPLOAD_DIR, url.lstrip("/")), "rb") as f:
            return f.read()
    with httpx.Client(timeout=60, follow_redirects=True) as c:
        r = c.get(url)
        r.raise_for_status()
        return r.content

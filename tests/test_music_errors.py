"""A song ElevenLabs refuses: the reason goes to the logs, the credit comes back."""
import logging



def test_refused_song_is_logged_and_free(monkeypatch, caplog):
    import asyncio
    from types import SimpleNamespace

    import pytest
    from fastapi import HTTPException

    from api.routes import music
    from services import song_credits

    async def refuse(_):
        raise Exception("ElevenLabs Music API error: status_code: 401, quota_exceeded")

    released = []

    async def reserve(*a, **k):
        return SimpleNamespace(kind="free", duration=30, row_id="r1")

    monkeypatch.setattr(music.elevenlabs_service, "generate_music", refuse)
    monkeypatch.setattr(song_credits, "reserve", reserve)
    monkeypatch.setattr(song_credits, "release", lambda db, r: released.append(r.row_id))
    req = SimpleNamespace(lyrics=None, duration=30)
    with caplog.at_level(logging.ERROR), pytest.raises(HTTPException) as e:
        asyncio.run(music.generate_music(req, SimpleNamespace(id="u1"), None, None, None))
    assert e.value.status_code == 500 and "quota" not in str(e.value.detail)
    assert released == ["r1"] and "quota_exceeded" in caplog.text


def _refusal(suggestion):
    class Refused(Exception):
        status_code = 400
        body = {"detail": {"status": "bad_prompt", "message": "rules", "data": {"prompt_suggestion": suggestion} if suggestion else {}}}
    return Refused("refused")


def _compose(monkeypatch, answers):
    """Fake ElevenLabs: each call takes the next answer, an exception or a song."""
    from types import SimpleNamespace
    from services.elevenlabs_service import elevenlabs_service as service
    prompts = []

    async def compose_detailed(prompt, **_):
        prompts.append(prompt)
        a = answers[len(prompts) - 1]
        if isinstance(a, Exception):
            raise a
        return SimpleNamespace(audio=a, json={})

    monkeypatch.setattr(service, "client", SimpleNamespace(music=SimpleNamespace(compose_detailed=compose_detailed)))
    return service, prompts


def test_refused_prompt_retries_with_the_suggestion_and_the_same_lyrics(monkeypatch):
    import asyncio
    service, prompts = _compose(monkeypatch, [_refusal("A calm jazz track"), b"mp3"])
    audio, _ = asyncio.run(service._generate_complete_song("Inspired by: X", "my own words", 30000, "English"))
    assert audio == b"mp3" and len(prompts) == 2
    assert prompts[1].startswith("A calm jazz track") and "my own words" in prompts[1] and "Inspired by" not in prompts[1]


def test_refused_twice_or_without_a_suggestion_gives_up(monkeypatch):
    import asyncio
    import pytest
    from services.elevenlabs_service import PromptSafetyError
    for answers, calls in (([_refusal("A"), _refusal("B")], 2), ([_refusal(None)], 1)):
        service, prompts = _compose(monkeypatch, answers)
        with pytest.raises(PromptSafetyError):
            asyncio.run(service._generate_complete_song("p", "my own words", 30000, "English"))
        assert len(prompts) == calls

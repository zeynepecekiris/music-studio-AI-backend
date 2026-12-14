import logging
from fastapi import APIRouter, HTTPException, UploadFile, File, Depends, Header
from sqlalchemy.orm import Session
from fastapi.responses import FileResponse, JSONResponse
from typing import List, Optional
import os

from models.schemas import (
    MusicGenerationRequest,
    MusicGenerationResponse,
    ErrorResponse
)
from services.elevenlabs_service import elevenlabs_service, PromptSafetyError
from services.auth_service import get_current_user
from services import song_credits
from db.models import User
from db.session import get_db
from api.routes.songs import save_generated_song
from config.settings import settings

router = APIRouter(prefix="/api/music", tags=["music"])
logger = logging.getLogger(__name__)

@router.post("/generate", response_model=MusicGenerationResponse)
async def generate_music(
    request: MusicGenerationRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    x_device_token: Optional[str] = Header(None),
    x_client_features: Optional[str] = Header(None),
):
    """
    Generate music with vocals based on lyrics and preferences.
    Credits are checked here (services.song_credits): 402 {code: PAYWALL} when none are left.
    """
    # Validate request. Lyrics are optional for instrumental music
    if request.lyrics and len(request.lyrics.strip()) < 10:
        raise HTTPException(
            status_code=400,
            detail="Lyrics must be at least 10 characters long when provided"
        )
    if request.duration < 15 or request.duration > 300:
        raise HTTPException(
            status_code=400,
            detail="Duration must be between 15 and 300 seconds"
        )

    reservation = await song_credits.reserve(db, current_user, request.duration, x_device_token, x_client_features)
    # The free song is always FREE_SONG_SECONDS long, whatever the app asked for
    request.duration = reservation.duration

    try:
        music_response = await elevenlabs_service.generate_music(request)
    except PromptSafetyError as safety_error:
        song_credits.release(db, reservation)
        raise HTTPException(
            status_code=400,
            detail={
                "code": "BAD_PROMPT",
                "message": str(safety_error),
                "promptSuggestion": safety_error.suggestion,
                "detail": safety_error.detail,
            },
        )
    except Exception as e:
        song_credits.release(db, reservation)
        # The app only shows "server error", so the reason has to be in the logs
        logger.error("Song generation failed (user %s, %s s): %s", current_user.id, request.duration, str(e)[:1500])
        raise HTTPException(status_code=500, detail="Error generating music")

    await song_credits.confirm(current_user, reservation, music_response.id)

    # Keep the song: cloud storage + the user's song list (profile, wall, chat).
    # A storage hiccup must not cost the user the song they just made.
    try:
        song = await save_generated_song(db, current_user, request, music_response)
        music_response.stored_audio_url = song.audio_url
    except Exception:
        db.rollback()
        logger.exception("Could not save generated song %s", music_response.id)

    return music_response


@router.get("/quota")
async def get_song_quota(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    x_device_token: Optional[str] = Header(None),
    x_client_features: Optional[str] = Header(None),
):
    """Songs left this billing period (Pro) or whether the free song is still available."""
    return await song_credits.status(db, current_user, x_device_token, x_client_features)


@router.get("/download/{audio_id}")
async def download_music(audio_id: str):
    """
    Download generated music file
    """
    try:
        audio_path = os.path.join(settings.UPLOAD_DIR, "music", f"{audio_id}.mp3")
        
        if not os.path.exists(audio_path):
            raise HTTPException(
                status_code=404,
                detail="Music file not found"
            )
        
        return FileResponse(
            path=audio_path,
            media_type="audio/mpeg",
            filename=f"generated_music_{audio_id}.mp3"
        )
        
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error downloading music: {str(e)}"
        )

@router.get("/voices", response_model=List[dict])
async def get_available_voices():
    """
    Get list of available voices for music generation
    """
    try:
        voices = await elevenlabs_service.get_available_voices()
        return voices
        
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error fetching voices: {str(e)}"
        )

@router.post("/clone-voice", response_model=dict)
async def clone_voice(
    name: str,
    description: str,
    files: List[UploadFile] = File(...)
):
    """
    Clone a custom voice from audio samples
    """
    try:
        if len(files) < 3:
            raise HTTPException(
                status_code=400,
                detail="At least 3 audio samples required for voice cloning"
            )
        
        # Read file data
        file_data = []
        for file in files:
            if not file.content_type.startswith('audio/'):
                raise HTTPException(
                    status_code=400,
                    detail="Only audio files are allowed"
                )
            content = await file.read()
            file_data.append(content)
        
        # Clone voice
        result = await elevenlabs_service.clone_voice(
            name=name,
            description=description,
            files=file_data
        )
        
        return result
        
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error cloning voice: {str(e)}"
        )

@router.delete("/voices/{voice_id}")
async def delete_voice(voice_id: str):
    """
    Delete a custom cloned voice
    """
    try:
        # This would call ElevenLabs API to delete the voice
        # Implementation depends on ElevenLabs API capabilities
        
        return {"message": f"Voice {voice_id} deleted successfully"}
        
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error deleting voice: {str(e)}"
        )

@router.post("/enhance/{audio_id}")
async def enhance_audio(audio_id: str, enhancement_type: str = "music"):
    """
    Enhance generated audio with background music and effects
    """
    try:
        audio_path = os.path.join(settings.UPLOAD_DIR, "music", f"{audio_id}.mp3")
        
        if not os.path.exists(audio_path):
            raise HTTPException(
                status_code=404,
                detail="Audio file not found"
            )
        
        enhanced_path = await elevenlabs_service.enhance_audio(
            audio_path=audio_path,
            enhancement_type=enhancement_type
        )
        
        return {
            "message": "Audio enhanced successfully",
            "enhanced_audio_url": f"/music/enhanced_{audio_id}.mp3"
        }
        
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error enhancing audio: {str(e)}"
        )

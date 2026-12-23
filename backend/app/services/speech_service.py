from typing import Optional
from sqlalchemy.orm import Session
from app.integrations.registry import ProviderRegistry, provider_registry
from app.router.omni_router import OmniRouter, omni_router


class SpeechService:
    """Modular Speech-to-Text and Text-to-Speech service routed via OmniRouter."""

    def __init__(
        self,
        router: Optional[OmniRouter] = None,
        registry: Optional[ProviderRegistry] = None,
    ) -> None:
        self.router = router or omni_router
        self.registry = registry or provider_registry

    async def speech_to_text(
        self,
        db: Session,
        user_id: str,
        audio_bytes: bytes,
        mime_type: str = "audio/webm",
        language: Optional[str] = None,
    ) -> str:
        response = await self.router.route_stt(
            db=db,
            audio_bytes=audio_bytes,
            mime_type=mime_type,
            user_id=user_id,
            language=language,
        )
        return response.content

    async def text_to_speech(
        self,
        db: Session,
        text: str,
        voice: Optional[str] = None,
        user_id: Optional[str] = None,
        language: Optional[str] = None,
    ) -> tuple[bytes, str]:
        return await self.router.route_tts(
            db=db,
            text=text,
            voice=voice,
            user_id=user_id,
            language=language,
        )


speech_service = SpeechService()

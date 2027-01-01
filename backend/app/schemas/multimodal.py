from typing import Any, Optional
from pydantic import BaseModel, Field


class ImageGenerationRequest(BaseModel):
    prompt: str = Field(min_length=3, max_length=2000)
    width: int = Field(default=768, ge=256, le=1024)
    height: int = Field(default=768, ge=256, le=1024)


class ImageTransformRequest(BaseModel):
    reference_file_id: str = Field(min_length=1, max_length=64)
    prompt: str = Field(default="", max_length=2000)
    preset_id: str = Field(default="custom", max_length=64)
    strength: float = Field(default=0.55, ge=0.15, le=0.92)
    enhance_prompt: bool = Field(default=True)
    allow_community_provider: bool = Field(default=False)
    width: int = Field(default=768, ge=512, le=1024)
    height: int = Field(default=768, ge=512, le=1024)


class VisionAnalysisRequest(BaseModel):
    file_id: str
    prompt: str = Field(default="Describe this image in detail.", max_length=4000)


class OCRRequest(BaseModel):
    file_id: str


class TTSRequest(BaseModel):
    text: str = Field(min_length=1, max_length=5000)
    voice: Optional[str] = None
    language: Optional[str] = Field(default=None, max_length=16)


class SemanticSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    file_ids: list[str] = Field(default_factory=list)
    top_k: int = Field(default=5, ge=1, le=20)


class RerankRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    documents: list[str] = Field(min_length=1, max_length=50)
    top_k: int = Field(default=5, ge=1, le=20)


class RenderPreviewRequest(BaseModel):
    content: str = Field(min_length=1, max_length=100000)
    title: str = Field(default="Generated Preview", max_length=120)


class VideoQuestionRequest(BaseModel):
    question: str = Field(min_length=2, max_length=2000)
    max_frames: Optional[int] = Field(default=None, ge=1, le=12)


class MultimodalResultResponse(BaseModel):
    success: bool
    result_text: Optional[str] = None
    file_id: Optional[str] = None
    url: Optional[str] = None
    data: dict[str, Any] = Field(default_factory=dict)

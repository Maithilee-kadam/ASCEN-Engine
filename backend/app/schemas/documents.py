from typing import Any, Optional
from pydantic import BaseModel, Field


class DocumentSummarizeRequest(BaseModel):
    focus: Optional[str] = Field(default=None, max_length=500)
    max_words: int = Field(default=250, ge=50, le=1000)


class DocumentAskRequest(BaseModel):
    file_ids: list[str] = Field(min_length=1, max_length=10)
    question: str = Field(min_length=2, max_length=2000)
    top_k: int = Field(default=6, ge=1, le=15)


class DocumentCompareRequest(BaseModel):
    file_ids: list[str] = Field(min_length=2, max_length=5)
    aspect: Optional[str] = Field(default=None, max_length=500)


class DocumentExtractRequest(BaseModel):
    fields: list[str] = Field(default_factory=list, max_length=20)
    include_ai_summary: bool = False

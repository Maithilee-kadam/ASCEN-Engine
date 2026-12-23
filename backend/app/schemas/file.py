from datetime import datetime
from typing import Optional
from pydantic import BaseModel, ConfigDict


class FileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    original_name: str
    mime_type: str
    size_bytes: int
    category: str
    project_id: Optional[str] = None
    extracted_preview: Optional[str] = None
    download_url: str
    created_at: datetime

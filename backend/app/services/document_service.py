import io
import json
from pathlib import Path
from docx import Document as DocxDocument
from pypdf import PdfReader


class DocumentService:
    """Extracts readable text and chunks from uploaded PDF, DOCX, TXT, MD, CSV, and JSON files."""

    def extract_text(self, file_path: Path, extension: str) -> str:
        ext = extension.lower()
        data = file_path.read_bytes()

        if ext in (".txt", ".md", ".csv"):
            return data.decode("utf-8", errors="replace").strip()

        if ext == ".json":
            try:
                parsed = json.loads(data.decode("utf-8", errors="replace"))
                return json.dumps(parsed, indent=2)
            except Exception:
                return data.decode("utf-8", errors="replace").strip()

        if ext == ".pdf":
            reader = PdfReader(io.BytesIO(data))
            pages = []
            for idx, page in enumerate(reader.pages):
                txt = (page.extract_text() or "").strip()
                if txt:
                    pages.append(f"[Page {idx + 1}]\n{txt}")
            return "\n\n".join(pages).strip()

        if ext == ".docx":
            doc = DocxDocument(io.BytesIO(data))
            paragraphs = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
            return "\n\n".join(paragraphs).strip()

        return ""

    def chunk_text(self, text: str, chunk_size: int = 800, overlap: int = 120) -> list[str]:
        cleaned = (text or "").strip()
        if not cleaned:
            return []
        chunks: list[str] = []
        start = 0
        length = len(cleaned)
        while start < length:
            end = min(start + chunk_size, length)
            chunk = cleaned[start:end].strip()
            if chunk:
                chunks.append(chunk)
            if end >= length:
                break
            start = max(end - overlap, start + 1)
        return chunks


document_service = DocumentService()

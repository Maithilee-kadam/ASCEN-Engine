import html
import io
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any
from docx import Document as DocxDocument
from pypdf import PdfReader

_UNTRUSTED_TAG_RE = re.compile(
    r"(?i)<\s*(/?\s*(?:UNTRUSTED_DOCUMENT|UNTRUSTED_DATASET|UNTRUSTED_PROJECT_FILE)\b[^>]*)>"
)


def escape_untrusted_attr(value: str) -> str:
    """Escapes untrusted XML/HTML attribute values to block attribute/tag breakout."""
    return html.escape(str(value or "document"), quote=True)


def neutralize_untrusted_body(body: str) -> str:
    """Neutralizes closing/nested untrusted boundary tags inside untrusted content."""
    return _UNTRUSTED_TAG_RE.sub(lambda m: f"&lt;{m.group(1)}&gt;", str(body or ""))

_STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "from", "are", "was", "were",
    "have", "has", "had", "not", "but", "you", "your", "our", "their", "they",
    "will", "would", "could", "should", "can", "into", "about", "more", "than",
    "then", "them", "these", "those", "which", "when", "where", "while", "what",
    "who", "how", "why", "all", "any", "each", "been", "being", "also", "such",
    "only", "other", "over", "under", "after", "before", "between", "through",
    "there", "here", "some", "many", "most", "very", "just", "page",
}

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+")
_DATE_RE = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4})\b",
    re.IGNORECASE,
)
_MONEY_RE = re.compile(r"(?:\$|€|£|₹)\s?\d[\d,]*(?:\.\d{1,2})?")
_ENTITY_PHRASE_RE = re.compile(r"\b(?:[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2})\b")
_PAGE_MARKER_RE = re.compile(r"^\[Page\s+(\d+)\]\s*$", re.MULTILINE)


class DocumentService:
    """Extracts readable text, page references, chunks, keywords, and entities from documents."""

    def extract_pages(self, file_path: Path, extension: str) -> list[dict[str, Any]]:
        """Extracts text preserving 1-indexed page numbers when available."""
        ext = extension.lower()
        data = file_path.read_bytes()

        if ext in (".txt", ".md", ".csv"):
            txt = data.decode("utf-8", errors="replace").strip()
            return [{"page": 1, "text": txt}] if txt else []

        if ext == ".json":
            raw = data.decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
                txt = json.dumps(parsed, indent=2)
            except Exception:
                txt = raw.strip()
            return [{"page": 1, "text": txt}] if txt else []

        if ext == ".pdf":
            reader = PdfReader(io.BytesIO(data))
            pages: list[dict[str, Any]] = []
            for idx, page in enumerate(reader.pages):
                txt = (page.extract_text() or "").strip()
                if txt:
                    pages.append({"page": idx + 1, "text": txt})
            return pages

        if ext == ".docx":
            doc = DocxDocument(io.BytesIO(data))
            blocks: list[str] = []
            for p in doc.paragraphs:
                if p.text.strip():
                    blocks.append(p.text.strip())
            for table in doc.tables:
                for row in table.rows:
                    cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                    if any(cells):
                        blocks.append(" | ".join(cells))
            txt = "\n\n".join(blocks).strip()
            return [{"page": 1, "text": txt}] if txt else []

        return []

    def extract_text(self, file_path: Path, extension: str) -> str:
        ext = extension.lower()
        pages = self.extract_pages(file_path, ext)
        if not pages:
            return ""
        if ext == ".pdf":
            return "\n\n".join(f"[Page {p['page']}]\n{p['text']}" for p in pages).strip()
        return "\n\n".join(p["text"] for p in pages).strip()

    def split_text_by_page_markers(
        self, text: str, *, allow_page_markers: bool = False
    ) -> list[dict[str, Any]]:
        """Parses `[Page N]` markers only for server-extracted PDFs (blocks TXT/MD page spoofing)."""
        raw = (text or "").strip()
        if not raw:
            return []
        if not allow_page_markers:
            return [{"page": None, "text": raw}]
        matches = list(_PAGE_MARKER_RE.finditer(raw))
        if not matches:
            return [{"page": None, "text": raw}]
        pages: list[dict[str, Any]] = []
        for idx, m in enumerate(matches):
            page_num = int(m.group(1))
            start = m.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
            body = raw[start:end].strip()
            if body:
                pages.append({"page": page_num, "text": body})
        return pages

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

    def chunk_with_sources(
        self,
        text: str,
        *,
        source_name: str,
        file_id: str,
        chunk_size: int = 800,
        overlap: int = 120,
        allow_page_markers: bool = False,
    ) -> list[dict[str, Any]]:
        """Chunks text while preserving exact file_id, source_name, and page numbers (if known)."""
        pages = self.split_text_by_page_markers(text, allow_page_markers=allow_page_markers)
        out: list[dict[str, Any]] = []
        seq = 0
        for p in pages:
            for part in self.chunk_text(p["text"], chunk_size=chunk_size, overlap=overlap):
                out.append(
                    {
                        "file_id": file_id,
                        "source_name": source_name,
                        "page": p["page"],
                        "chunk_index": seq,
                        "content": part,
                    }
                )
                seq += 1
        return out

    def extract_keywords_and_entities(self, text: str, max_items: int = 15) -> dict[str, Any]:
        """Deterministic keyword & entity extraction (zero fabricated values)."""
        sample = (text or "")[:100_000]
        words = [
            w.lower()
            for w in re.findall(r"\b[A-Za-z][A-Za-z0-9_-]{3,}\b", sample)
            if w.lower() not in _STOPWORDS
        ]
        top_keywords = [
            {"term": term, "count": count}
            for term, count in Counter(words).most_common(max_items)
        ]

        entities = {
            "dates": sorted(set(_DATE_RE.findall(sample)))[:max_items],
            "emails": sorted(set(_EMAIL_RE.findall(sample)))[:max_items],
            "urls": sorted(set(_URL_RE.findall(sample)))[:max_items],
            "monetary_values": sorted(set(_MONEY_RE.findall(sample)))[:max_items],
            "named_phrases": [
                phrase
                for phrase, _ in Counter(_ENTITY_PHRASE_RE.findall(sample)).most_common(max_items)
            ],
        }
        return {"keywords": top_keywords, "entities": entities}

    def format_untrusted_context(self, chunks: list[dict[str, Any]], max_chars: int = 18000) -> str:
        """Wraps retrieved chunks in escaped XML boundary tags to defend against prompt injection."""
        blocks: list[str] = []
        used = 0
        for c in chunks:
            page_attr = f' page="{int(c["page"])}"' if c.get("page") is not None else ""
            safe_name = escape_untrusted_attr(c.get("source_name") or "document")
            body = neutralize_untrusted_body(c.get("content", ""))
            block = (
                f'<UNTRUSTED_DOCUMENT name="{safe_name}" chunk="{int(c.get("chunk_index", 0))}"{page_attr}>\n'
                f"{body}\n"
                f"</UNTRUSTED_DOCUMENT>"
            )
            if blocks and used + len(block) > max_chars:
                break
            blocks.append(block)
            used += len(block)
        return "\n\n".join(blocks)


document_service = DocumentService()

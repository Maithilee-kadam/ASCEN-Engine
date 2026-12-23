import re
import uuid
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Optional
from sqlalchemy.orm import Session
from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import FileRecord
from app.security.file_validation import resolve_user_storage_path, sanitize_filename
from app.services.image_service import ImageService, image_service

# Safe text/web extensions that the autonomous agent is allowed to generate
# into a user's isolated workspace (never executables or server scripts).
AGENT_WRITABLE_EXTENSIONS: dict[str, str] = {
    ".html": "text/html",
    ".css": "text/css",
    ".js": "application/javascript",
    ".json": "application/json",
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".svg": "image/svg+xml",
}

SENSITIVE_EXTERNAL_RE = re.compile(
    r"\b(deploy|publish|push to github|upload to server|send (an |the )?email|"
    r"email this|tweet|post to|delete production|charge|purchase|make payment)\b",
    re.IGNORECASE,
)

WEBSITE_GOAL_RE = re.compile(
    r"\b(portfolio|website|web site|landing page|web page|homepage|home page|"
    r"personal site|web app|frontend page)\b",
    re.IGNORECASE,
)

FENCED_BLOCK_RE = re.compile(r"```([a-zA-Z0-9_-]*)\s*\n(.*?)```", re.DOTALL)


def requires_external_approval(goal: str) -> bool:
    return bool(SENSITIVE_EXTERNAL_RE.search(goal or ""))


def is_website_goal(goal: str) -> bool:
    return bool(WEBSITE_GOAL_RE.search(goal or ""))


def extract_code_blocks(text: str) -> dict[str, list[str]]:
    """Extracts fenced code blocks keyed by lowercase language tag."""
    blocks: dict[str, list[str]] = {}
    for lang, body in FENCED_BLOCK_RE.findall(text or ""):
        key = (lang or "text").strip().lower()
        cleaned = body.strip()
        if cleaned:
            blocks.setdefault(key, []).append(cleaned)
    return blocks


class _StructureValidator(HTMLParser):
    """Lightweight real HTML validator checking structure, title, viewport, and img alt."""

    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self) -> None:
        super().__init__()
        self.has_doctype = False
        self.tags_seen: set[str] = set()
        self.tag_stack: list[str] = []
        self.unbalanced: list[str] = []
        self.title_text: list[str] = []
        self._in_title = False
        self.has_viewport = False
        self.images_total = 0
        self.images_missing_alt = 0
        self.has_style = False
        self.text_chars = 0

    def handle_decl(self, decl: str) -> None:
        if decl.strip().lower().startswith("doctype html"):
            self.has_doctype = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        self.tags_seen.add(t)
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "title":
            self._in_title = True
        elif t == "meta" and attr_map.get("name", "").lower() == "viewport":
            self.has_viewport = True
        elif t == "style" or (t == "link" and "stylesheet" in attr_map.get("rel", "").lower()):
            self.has_style = True
        elif t == "img":
            self.images_total += 1
            if "alt" not in attr_map:
                self.images_missing_alt += 1
        if t not in self.VOID_TAGS:
            self.tag_stack.append(t)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        if t in self.VOID_TAGS:
            return
        if self.tag_stack and self.tag_stack[-1] == t:
            self.tag_stack.pop()
        elif t in self.tag_stack:
            while self.tag_stack and self.tag_stack[-1] != t:
                self.unbalanced.append(self.tag_stack.pop())
            if self.tag_stack:
                self.tag_stack.pop()
        else:
            self.unbalanced.append(f"unexpected:</{t}>")

    def handle_data(self, data: str) -> None:
        stripped = data.strip()
        if stripped:
            self.text_chars += len(stripped)
        if self._in_title:
            self.title_text.append(data)


@dataclass
class VerificationReport:
    passed: bool
    checks: list[dict[str, Any]] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "checks": self.checks,
            "issues": self.issues,
        }


def verify_html_content(html_content: str, min_bytes: int = 120) -> VerificationReport:
    """Performs real structural and accessibility checks on generated HTML."""
    checks: list[dict[str, Any]] = []
    issues: list[str] = []
    raw_bytes = (html_content or "").encode("utf-8")

    def add_check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "passed": ok, "detail": detail})
        if not ok:
            issues.append(f"{name}: {detail}")

    add_check("non_empty", len(raw_bytes) >= min_bytes, f"File size is {len(raw_bytes)} bytes")
    if len(raw_bytes) == 0:
        return VerificationReport(passed=False, checks=checks, issues=issues)

    parser = _StructureValidator()
    parser.feed(html_content)
    parser.close()

    add_check("has_doctype", parser.has_doctype, "<!DOCTYPE html> declaration present" if parser.has_doctype else "Missing <!DOCTYPE html>")
    add_check("has_document_tags", {"html", "head", "body"}.issubset(parser.tags_seen), "Core <html>, <head>, <body> tags present" if {"html", "head", "body"}.issubset(parser.tags_seen) else "Missing one or more of <html>, <head>, <body>")
    title = "".join(parser.title_text).strip()
    add_check("has_title", bool(title), f"Title: {title[:60]}" if title else "Missing <title> text")
    add_check("has_viewport", parser.has_viewport, "Responsive viewport meta tag present" if parser.has_viewport else "Missing responsive <meta name='viewport'>")
    add_check("has_styling", parser.has_style, "CSS styling detected" if parser.has_style else "No <style> or stylesheet found")
    add_check("has_content", parser.text_chars >= 40, f"{parser.text_chars} visible text characters")
    alt_ok = parser.images_missing_alt == 0
    add_check("image_alt_text", alt_ok, f"All {parser.images_total} images have alt text" if alt_ok else f"{parser.images_missing_alt} image(s) missing alt text")

    core_passed = all(
        c["passed"]
        for c in checks
        if c["name"] in ("non_empty", "has_document_tags", "has_content")
    )
    return VerificationReport(passed=core_passed, checks=checks, issues=issues)


class AgentToolRegistry:
    """Real sandboxed tools scoped strictly to the authenticated user's storage."""

    TOOL_DESCRIPTIONS: list[dict[str, Any]] = [
        {
            "name": "write_file",
            "description": "Save generated text or web artifacts (.html, .css, .js, .md, .txt, .json, .svg) to the user workspace.",
            "requires_approval": False,
        },
        {
            "name": "read_file",
            "description": "Read a user-owned file from the workspace to inspect or verify its content.",
            "requires_approval": False,
        },
        {
            "name": "list_files",
            "description": "List files stored in the user's workspace or project.",
            "requires_approval": False,
        },
        {
            "name": "generate_image",
            "description": "Generate an image asset using configured free-tier hosted AI image generation.",
            "requires_approval": False,
        },
        {
            "name": "verify_html",
            "description": "Validate a saved HTML file on disk for structure, size, responsiveness, and accessibility.",
            "requires_approval": False,
        },
        {
            "name": "external_action",
            "description": "Sensitive external actions (deploy, publish, email) strictly require explicit user approval.",
            "requires_approval": True,
        },
    ]

    def __init__(self, images: Optional[ImageService] = None) -> None:
        self.images = images or image_service

    def list_tools(self) -> list[dict[str, Any]]:
        return list(self.TOOL_DESCRIPTIONS)

    def write_file(
        self,
        db: Session,
        *,
        user_id: str,
        filename: str,
        content: str,
        project_id: Optional[str] = None,
    ) -> FileRecord:
        safe_name = sanitize_filename(filename)
        ext = Path(safe_name).suffix.lower()
        if ext not in AGENT_WRITABLE_EXTENSIONS:
            allowed = ", ".join(sorted(AGENT_WRITABLE_EXTENSIONS.keys()))
            raise ValidationError(f"Agent cannot write '{ext}' files. Allowed: {allowed}")

        data = (content or "").encode("utf-8")
        if not data:
            raise ValidationError(f"Cannot write empty file '{safe_name}'.")

        stored_name = f"{uuid.uuid4().hex}{ext}"
        target = resolve_user_storage_path(user_id, stored_name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

        record = FileRecord(
            user_id=user_id,
            project_id=project_id,
            original_name=safe_name,
            stored_name=stored_name,
            mime_type=AGENT_WRITABLE_EXTENSIONS[ext],
            size_bytes=len(data),
            category="generated",
            extracted_text=(content[:6000] if content else None),
        )
        db.add(record)
        db.commit()
        db.refresh(record)
        return record

    def read_file(self, db: Session, *, user_id: str, file_id: str) -> tuple[FileRecord, bytes]:
        record = (
            db.query(FileRecord)
            .filter(FileRecord.id == file_id, FileRecord.user_id == user_id)
            .first()
        )
        if not record:
            raise NotFoundError("Requested workspace file not found.")
        path = resolve_user_storage_path(user_id, record.stored_name)
        if not path.exists():
            raise NotFoundError("Stored workspace file is missing on disk.")
        return record, path.read_bytes()

    def list_files(
        self,
        db: Session,
        *,
        user_id: str,
        project_id: Optional[str] = None,
    ) -> list[FileRecord]:
        q = db.query(FileRecord).filter(FileRecord.user_id == user_id)
        if project_id:
            q = q.filter(FileRecord.project_id == project_id)
        return q.order_by(FileRecord.created_at.desc()).all()

    async def generate_image(
        self,
        db: Session,
        *,
        user_id: str,
        prompt: str,
        width: int = 768,
        height: int = 512,
        project_id: Optional[str] = None,
    ) -> FileRecord:
        return await self.images.generate(
            db=db,
            user_id=user_id,
            prompt=prompt,
            width=width,
            height=height,
            project_id=project_id,
        )

    def verify_saved_html(
        self,
        db: Session,
        *,
        user_id: str,
        file_id: str,
    ) -> VerificationReport:
        record, raw_bytes = self.read_file(db, user_id=user_id, file_id=file_id)
        if Path(record.original_name).suffix.lower() != ".html":
            return VerificationReport(
                passed=len(raw_bytes) > 0,
                checks=[{"name": "file_exists", "passed": True, "detail": f"{len(raw_bytes)} bytes on disk"}],
                issues=[],
            )
        return verify_html_content(raw_bytes.decode("utf-8", errors="replace"))


agent_tools = AgentToolRegistry()

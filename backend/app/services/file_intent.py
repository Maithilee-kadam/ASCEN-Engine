"""Natural-language file generation intent detector and structured output parser."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from app.services.file_generation_service import GENERATED_FILE_FORMATS, GeneratedFileSpec

_ACTION_VERB_RE = re.compile(
    r"\b(generate|create|make|build|export|convert|save|produce|prepare|write|package|bundle|turn|compile|download|give|get|send|provide|want|need|output|render)\b",
    re.IGNORECASE,
)

# Terse / verbless file-export requests such as "pdf for this file", "this file as pdf",
# "main.py to pdf", "pdf of README.md", "pdf please", "zip for this project".
_TERSE_FILE_EXPORT_RE = re.compile(
    r"(?:^\s*(?:please\s+)?(?:a\s+|the\s+)?(?:pdf|zip|docx|xlsx|pptx|csv)\s+(?:for|of|from)\s+\S+)|"
    r"(?:\b(?:this|that|the|above|previous|last|generated|[A-Za-z0-9_./-]+\.[A-Za-z0-9]+)"
    r"(?:\s+(?:file|code|program|script|project|doc(?:ument)?|readme|workspace))?"
    r"\s+(?:as|to|into|in)\s+(?:a\s+|the\s+)?(?:pdf|zip|docx|xlsx|pptx|csv)\b)|"
    r"(?:^\s*(?:please\s+)?(?:a\s+|the\s+)?(?:pdf|zip)\s*(?:please|file|version|copy|export)?\s*[.!?]?\s*$)|"
    r"(?:\b(?:give|get|send|share|provide|want|need)\s+(?:me\s+)?(?:a\s+|the\s+)?(?:pdf|zip|docx|xlsx|pptx|csv)\b)",
    re.IGNORECASE,
)

# Questions/explanations that merely mention a format should NOT trigger file generation
_PURE_QUESTION_RE = re.compile(
    r"^\s*(?:what\s+is|what\s+are|why\s+|when\s+|who\s+|where\s+|how\s+(?:do|can|does|to|would)\s+|"
    r"explain\s+|describe\s+|compare\s+|difference\s+between|tell\s+me\s+about)\b",
    re.IGNORECASE,
)

# Explicit generation command appended to an explanatory prompt, e.g.:
# "Explain Machine Learning with headings and examples. Generate a PDF."
# "Explain RAG architecture and make a DOCX."
# "Compare SQL vs NoSQL. Export to XLSX."
_EXPLICIT_GEN_CLAUSE_RE = re.compile(
    r"(?:\band\s+|then\s+|also\s+|[.;,]\s+|\n\s*)(?:please\s+)?(?:can\s+you\s+)?"
    r"(?:save|export|generate|create|make|build|produce|prepare|download|convert|package|bundle|turn|output|render)\b"
    r".{0,55}\b(?:files?|pdf|docx|word\s+doc(?:ument)?|xlsx|excel|spreadsheet|workbook|pptx|powerpoint|presentation|slides?|zip|archive|csv|markdown|md|txt|text\s+file)\b",
    re.IGNORECASE | re.DOTALL,
)

_CONVERSATION_ZIP_RE = re.compile(
    r"\b(?:zip|archive|package|bundle)\b.{0,60}\b(?:all|every|the|these|previous|generated|created)\b"
    r".{0,45}\b(?:files?|documents?|attachments?)\b.{0,35}\b(?:conversation|chat|session|here|above|so\s+far)\b|"
    r"\ball\s+(?:the\s+)?files?\s+(?:created|generated)\s+in\s+this\s+(?:conversation|chat|session)\b",
    re.IGNORECASE,
)

_CONVERT_RE = re.compile(
    r"\b(?:convert|export|save|turn|make|generate)\b.{0,60}\b(?:this|above|previous|text|content|notes?|response|message|answer|summary|report|explanation|following)\b"
    r".{0,40}\b(?:into|to|as|from)\b|"
    r"\b(?:make|generate|create)\s+(?:a\s+)?(?:professional\s+)?pdf\s+from\b",
    re.IGNORECASE,
)

_PROJECT_ZIP_RE = re.compile(
    r"\b(?:project|app|application|repo|repository|package|starter|boilerplate|template)\b.{0,80}\b(?:zip|archive)\b|"
    r"\b(?:zip|archive)\b.{0,60}\b(?:project|app|folders?|frontend|backend)\b",
    re.IGNORECASE,
)

_EXPLICIT_FILENAME_RE = re.compile(
    r"\b([A-Za-z0-9][A-Za-z0-9._-]{0,80}\.(?:pdf|docx|xlsx|pptx|csv|txt|md|json|py|js|html|css|zip))\b",
    re.IGNORECASE,
)

_FORMAT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (".pdf", re.compile(r"\bpdf\b|\.pdf\b", re.IGNORECASE)),
    (".docx", re.compile(r"\b(?:docx|word\s+doc(?:ument)?|ms\s+word|microsoft\s+word)\b|\.docx\b", re.IGNORECASE)),
    (".xlsx", re.compile(r"\b(?:xlsx|excel(?:\s+(?:sheet|file|spreadsheet|workbook))?|spreadsheet|workbook)\b|\.xlsx\b", re.IGNORECASE)),
    (".pptx", re.compile(r"\b(?:pptx|powerpoint|power\s+point|slide\s+deck|presentation\s+slides?|slides?\s+presentation|\bppt\b)\b|\.pptx\b", re.IGNORECASE)),
    (".zip", re.compile(r"\b(?:zip(?:\s+(?:file|archive|package))?|archive)\b|\.zip\b", re.IGNORECASE)),
    (".csv", re.compile(r"\bcsv(?:\s+file)?\b|\.csv\b", re.IGNORECASE)),
    (".json", re.compile(r"\bjson(?:\s+file)?\b|\.json\b", re.IGNORECASE)),
    (".md", re.compile(r"\b(?:markdown(?:\s+file|\s+doc(?:ument)?)?|\.md\b|readme\.md)\b", re.IGNORECASE)),
    (".txt", re.compile(r"\b(?:txt|plain\s+text(?:\s+file)?|text\s+file)\b|\.txt\b", re.IGNORECASE)),
    (".py", re.compile(r"\bpython\s+(?:file|source\s+file|script\s+file)\b|\.py\b", re.IGNORECASE)),
    (".js", re.compile(r"\b(?:javascript|js)\s+(?:file|source\s+file|script\s+file)\b|\.js\b", re.IGNORECASE)),
    (".html", re.compile(r"\bhtml\s+(?:file|document)\b|\.html\b", re.IGNORECASE)),
    (".css", re.compile(r"\b(?:css\s+(?:file|stylesheet)|stylesheet\s+file)\b|\.css\b", re.IGNORECASE)),
]

# Formats that strongly indicate a real downloadable file even with softer phrasing
_STRONG_DOC_FORMATS = {".pdf", ".docx", ".xlsx", ".pptx", ".zip", ".csv"}

_COUNT_RE = re.compile(r"\b(\d{1,4})\s+(?:sample\s+)?(?:student\s+|user\s+|employee\s+|product\s+|sales\s+)?(records?|rows?|entries|items|slides?|pages?)\b", re.IGNORECASE)


@dataclass
class FileGenerationIntent:
    formats: list[str] = field(default_factory=list)
    requested_filenames: list[str] = field(default_factory=list)
    is_conversation_zip: bool = False
    is_convert_request: bool = False
    is_project_zip: bool = False
    row_count_hint: Optional[int] = None
    slide_count_hint: Optional[int] = None


def detect_file_generation_request(
    prompt: str,
    *,
    explicit_mode: str = "auto",
) -> Optional[FileGenerationIntent]:
    """Detects whether a natural-language user prompt asks to generate downloadable file(s)."""
    if explicit_mode == "image":
        return None
    text = (prompt or "").strip()
    if not text:
        return None

    # Never hijack pure conceptual questions unless they explicitly ask to generate/export/save/create a file
    if _PURE_QUESTION_RE.search(text) and not _EXPLICIT_GEN_CLAUSE_RE.search(text):
        return None

    # Direct conversation-ZIP shortcut
    if _CONVERSATION_ZIP_RE.search(text):
        explicit_names = _EXPLICIT_FILENAME_RE.findall(text)
        zip_names = [n for n in explicit_names if n.lower().endswith(".zip")]
        return FileGenerationIntent(
            formats=[".zip"],
            requested_filenames=zip_names,
            is_conversation_zip=True,
        )

    # Ignore pure image generation prompts unless a document/archive format is also requested
    if re.search(r"\b(?:generate|create|draw|paint|sketch|render)\b.{0,40}\b(?:image|picture|photo|illustration|artwork|logo|wallpaper)\b", text, re.IGNORECASE):
        if not any(pat.search(text) for ext, pat in _FORMAT_PATTERNS if ext in _STRONG_DOC_FORMATS):
            return None

    # Must contain a creation/conversion/packaging verb, "downloadable <format>", or terse export phrasing
    has_verb = (
        bool(_ACTION_VERB_RE.search(text))
        or bool(re.search(r"\bdownload(?:able)?\b", text, re.IGNORECASE))
        or bool(_TERSE_FILE_EXPORT_RE.search(text))
    )
    if not has_verb:
        return None

    # Ignore summarization/analysis-only prompts on uploaded files unless output format creation is asked
    if re.match(r"^\s*(?:summarize|analy[sz]e|read|review|extract\s+from|ask|list)\b", text, re.IGNORECASE):
        if not re.search(
            r"\b(?:save|export|convert|generate|create|download|as\s+a?\s*(?:pdf|docx|word|xlsx|excel|pptx|csv|json|md|txt|zip))\b",
            text,
            re.IGNORECASE,
        ):
            return None

    # Detect explicit filenames first
    explicit_names = list(dict.fromkeys(_EXPLICIT_FILENAME_RE.findall(text)))

    matched_formats: list[str] = []
    for ext, pat in _FORMAT_PATTERNS:
        if pat.search(text) and ext not in matched_formats:
            matched_formats.append(ext)

    if not matched_formats and not explicit_names:
        return None

    # Check phrasing for code/web files vs normal chat code snippets
    # e.g. "Write a Python function" should stay normal chat; "Create a Python file scraper.py" generates a file
    if matched_formats and all(f in (".py", ".js", ".html", ".css", ".txt", ".md", ".json") for f in matched_formats):
        has_explicit_file_intent = bool(explicit_names) or bool(
            re.search(
                r"\b(?:file|download(?:able)?|save\s+as|export\s+as|convert\s+to|attachment|stylesheet)\b",
                text,
                re.IGNORECASE,
            )
        )
        if not has_explicit_file_intent:
            return None

    # Avoid hijacking single-file "Create a PowerPoint presentation" by matching stray "presentation"
    is_project_zip = ".zip" in matched_formats and bool(_PROJECT_ZIP_RE.search(text))
    is_convert = bool(_CONVERT_RE.search(text))

    # If user explicitly named files, keep their extensions included
    for fname in explicit_names:
        ext = "." + fname.rsplit(".", 1)[-1].lower()
        if ext in GENERATED_FILE_FORMATS and ext not in matched_formats:
            matched_formats.append(ext)

    # Extract numeric count hints (rows / slides)
    row_hint: Optional[int] = None
    slide_hint: Optional[int] = None
    for num_str, unit in _COUNT_RE.findall(text):
        n = int(num_str)
        if re.match(r"slides?", unit, re.IGNORECASE):
            slide_hint = max(2, min(n, 30))
        elif re.match(r"(?:records?|rows?|entries|items)", unit, re.IGNORECASE):
            row_hint = max(1, min(n, 500))

    # If user asked for a project ZIP containing multiple files, prioritize ZIP as final artifact
    if is_project_zip:
        primary_formats = [".zip"]
    else:
        primary_formats = matched_formats

    return FileGenerationIntent(
        formats=primary_formats,
        requested_filenames=explicit_names,
        is_conversation_zip=False,
        is_convert_request=is_convert,
        is_project_zip=is_project_zip,
        row_count_hint=row_hint,
        slide_count_hint=slide_hint,
    )


def build_file_generation_system_prompt(intent: FileGenerationIntent) -> str:
    """Builds a strict JSON-returning system prompt tailored to the requested format(s)."""
    fmt_instructions: list[str] = []
    if ".pdf" in intent.formats or ".docx" in intent.formats:
        fmt_instructions.append(
            "- For `.pdf` / `.docx`: include `filename`, `title`, `subtitle`, and `content` "
            "(rich well-structured Markdown with `#`/`##`/`###` headings, subheadings, paragraphs, "
            "bullet points, numbered lists, Markdown tables, fenced code blocks, concrete examples, "
            "and a clear conclusion section when appropriate)."
        )
    if ".xlsx" in intent.formats:
        rows_note = f" Include all {intent.row_count_hint} realistic rows." if intent.row_count_hint else ""
        fmt_instructions.append(
            "- For `.xlsx`: include `filename`, `title`, and `sheets` array where each sheet has "
            "`name`, `columns` (list of header strings), and `rows` (list of row arrays with real numbers/strings; "
            "you may include safe Excel formulas like `=SUM(D2:D11)` or `=AVERAGE(D2:D11)`)." + rows_note
        )
    if ".pptx" in intent.formats:
        slide_note = f" Create around {intent.slide_count_hint} slides." if intent.slide_count_hint else " Create 6-8 informative slides."
        fmt_instructions.append(
            "- For `.pptx`: include `filename`, `title`, `subtitle`, and `slides` array where each slide has "
            "`title`, optional `subtitle`, `bullets` (3-6 concise bullet points), optional `table` (array of rows), "
            "or optional `code` block. Include a clear conclusion/summary slide." + slide_note
        )
    if ".csv" in intent.formats:
        rows_note = f" Include all {intent.row_count_hint} rows." if intent.row_count_hint else ""
        fmt_instructions.append(
            "- For `.csv`: include `filename`, `columns` (list of headers), and `rows` (list of row arrays)." + rows_note
        )
    if ".zip" in intent.formats:
        fmt_instructions.append(
            "- For `.zip`: include `filename` (ending in `.zip`), `title`, `root_folder`, and `files` array "
            "where each entry has `path` (safe relative path, e.g. `backend/main.py`, `frontend/index.html`, `README.md`) "
            "and `content` (complete working file text). Always include a `README.md`. "
            "NEVER include `.env` secrets, `node_modules`, `.venv`, `__pycache__`, or executable binaries."
        )
    if any(f in intent.formats for f in (".txt", ".md", ".json", ".py", ".js", ".html", ".css")):
        fmt_instructions.append(
            "- For `.txt`, `.md`, `.json`, `.py`, `.js`, `.html`, `.css`: include `filename` and complete `content` "
            "(for `.json`, `content` may be a JSON object/array or valid JSON string)."
        )

    explicit_hint = ""
    if intent.requested_filenames:
        explicit_hint = f"\nUse exact requested filename(s) when appropriate: {', '.join(intent.requested_filenames)}."

    return (
        "You are ASCEN Engine's document & file generation subsystem. "
        "Your ONLY job right now is to return a valid JSON object describing the exact file(s) to generate. "
        "The backend will create the REAL downloadable files from your JSON and attach them to the chat response. "
        "DO NOT claim to have written files to disk yourself. DO NOT output prose outside the JSON.\n\n"
        "Content quality & truthfulness rules:\n"
        "- Preserve the user's original intent, requirements, structure, and important information.\n"
        "- Write thorough, well-organized, professionally formatted content (do not stub or truncate requested sections).\n"
        "- NEVER fabricate facts, citations, references, statistics, benchmarks, or external sources.\n"
        "- Use headings, subheadings, bullet points, numbered lists, tables, code blocks, examples, and conclusions where requested or helpful.\n"
        "- If multiple formats are requested, include one entry in `files` per requested format.\n\n"
        "Required JSON schema:\n"
        "{\n"
        '  "summary": "Brief 1-2 sentence confirmation describing the generated document(s).",\n'
        '  "files": [\n'
        '    { "filename": "example.pdf", "title": "...", "subtitle": "...", "content": "..." }\n'
        "  ]\n"
        "}\n\n"
        "Format-specific rules:\n"
        + "\n".join(fmt_instructions)
        + explicit_hint
        + "\nReturn ONLY valid JSON."
    )


def _extract_json_object(raw_text: str) -> Optional[dict[str, Any]]:
    text = (raw_text or "").strip()
    if not text:
        return None
    # Strip fenced ```json ... ``` wrapper if present
    fence = re.match(r"^```(?:json)?\s*\n(.*?)\n```\s*$", text, re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    for strict in (True, False):
        try:
            obj = json.loads(text, strict=strict)
            return obj if isinstance(obj, dict) else None
        except Exception:
            pass
    # Fallback: locate outermost {...} block
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        snippet = text[start : end + 1]
        for strict in (True, False):
            try:
                obj = json.loads(snippet, strict=strict)
                return obj if isinstance(obj, dict) else None
            except Exception:
                pass
    return None


def _derive_default_filename(prompt: str, ext: str) -> str:
    stop = {
        "generate", "create", "make", "build", "export", "convert", "save", "produce",
        "prepare", "write", "package", "bundle", "turn", "a", "an", "the", "me", "my",
        "this", "into", "to", "as", "for", "of", "on", "about", "in", "with", "and",
        "pdf", "docx", "word", "document", "report", "xlsx", "excel", "sheet", "spreadsheet",
        "pptx", "powerpoint", "presentation", "slides", "csv", "txt", "text", "md", "markdown",
        "json", "py", "python", "js", "javascript", "html", "css", "zip", "archive", "file",
        "please", "can", "you", "could", "containing", "all",
    }
    words = [
        w.capitalize()
        for w in re.findall(r"[A-Za-z0-9]+", prompt or "")
        if w.lower() not in stop and len(w) > 1
    ]
    stem = "_".join(words[:5]) or "Generated_File"
    return f"{stem}{ext}"


def parse_file_generation_response(
    raw_text: str,
    intent: FileGenerationIntent,
    prompt: str,
) -> tuple[str, list[GeneratedFileSpec]]:
    """Parses the LLM output into ``(summary, list[GeneratedFileSpec])``.

    Falls back gracefully to wrapping raw Markdown/code/text into the requested
    file format if the LLM did not emit strict JSON, so real files are always produced.
    """
    parsed = _extract_json_object(raw_text)
    specs: list[GeneratedFileSpec] = []
    summary = ""

    if parsed:
        summary = str(parsed.get("summary") or "").strip()
        raw_files = parsed.get("files")
        if isinstance(raw_files, list):
            for idx, entry in enumerate(raw_files):
                if not isinstance(entry, dict):
                    continue
                fallback_ext = intent.formats[idx] if idx < len(intent.formats) else (intent.formats[0] if intent.formats else ".txt")
                fname = str(entry.get("filename") or entry.get("name") or "").strip()
                if not fname:
                    fname = (
                        intent.requested_filenames[idx]
                        if idx < len(intent.requested_filenames)
                        else _derive_default_filename(prompt, fallback_ext)
                    )
                if "." not in fname.rsplit("/", 1)[-1]:
                    fname = f"{fname}{fallback_ext}"
                specs.append(
                    GeneratedFileSpec(
                        filename=fname,
                        content=entry.get("content", ""),
                        title=str(entry.get("title") or ""),
                        subtitle=str(entry.get("subtitle") or ""),
                        sheets=entry.get("sheets") if isinstance(entry.get("sheets"), list) else None,
                        slides=entry.get("slides") if isinstance(entry.get("slides"), list) else None,
                        columns=entry.get("columns") if isinstance(entry.get("columns"), list) else None,
                        rows=entry.get("rows") if isinstance(entry.get("rows"), list) else None,
                        files=entry.get("files") if isinstance(entry.get("files"), list) else None,
                        root_folder=str(entry.get("root_folder") or ""),
                    )
                )
        elif parsed.get("filename") or parsed.get("content") or parsed.get("sheets") or parsed.get("slides"):
            fallback_ext = intent.formats[0] if intent.formats else ".txt"
            fname = str(parsed.get("filename") or _derive_default_filename(prompt, fallback_ext))
            specs.append(
                GeneratedFileSpec(
                    filename=fname,
                    content=parsed.get("content", ""),
                    title=str(parsed.get("title") or ""),
                    subtitle=str(parsed.get("subtitle") or ""),
                    sheets=parsed.get("sheets") if isinstance(parsed.get("sheets"), list) else None,
                    slides=parsed.get("slides") if isinstance(parsed.get("slides"), list) else None,
                    columns=parsed.get("columns") if isinstance(parsed.get("columns"), list) else None,
                    rows=parsed.get("rows") if isinstance(parsed.get("rows"), list) else None,
                    files=parsed.get("files") if isinstance(parsed.get("files"), list) else None,
                    root_folder=str(parsed.get("root_folder") or ""),
                )
            )

    # Graceful fallback when the model returned plain Markdown / code / text instead of JSON
    if not specs and (raw_text or "").strip():
        target_ext = intent.formats[0] if intent.formats else ".txt"
        fname = (
            intent.requested_filenames[0]
            if intent.requested_filenames
            else _derive_default_filename(prompt, target_ext)
        )
        text = raw_text.strip()
        if target_ext == ".zip":
            # Try parsing === FILE: path === blocks if present
            from app.agent.project_builder import parse_multi_file_output

            multi = parse_multi_file_output(text)
            if multi:
                specs.append(
                    GeneratedFileSpec(
                        filename=fname,
                        title=_derive_default_filename(prompt, ".zip").replace(".zip", "").replace("_", " "),
                        files=[{"path": k, "content": v} for k, v in multi.items()],
                    )
                )
            else:
                specs.append(
                    GeneratedFileSpec(
                        filename=fname,
                        title="Generated Archive",
                        files=[{"path": "README.md", "content": text}],
                    )
                )
        elif target_ext == ".json":
            fence = re.search(r"```(?:json)?\s*\n(.*?)```", text, re.DOTALL | re.IGNORECASE)
            json_body = fence.group(1).strip() if fence else text
            specs.append(GeneratedFileSpec(filename=fname, content=json_body))
        elif target_ext in (".py", ".js", ".html", ".css", ".csv"):
            fence = re.search(r"```[a-zA-Z0-9_-]*\s*\n(.*?)```", text, re.DOTALL)
            code_body = fence.group(1).strip() if fence else text
            specs.append(GeneratedFileSpec(filename=fname, content=code_body))
        elif target_ext == ".xlsx":
            # Parse markdown table or CSV lines into a worksheet
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            rows_out: list[list[Any]] = []
            cols_out: list[str] = []
            for ln in lines:
                if "|" in ln and not re.match(r"^\|?\s*:?-{2,}", ln):
                    cells = [c.strip() for c in ln.strip("|").split("|")]
                    if not cols_out:
                        cols_out = cells
                    else:
                        rows_out.append(cells)
            if not cols_out:
                cols_out = ["Content"]
                rows_out = [[ln] for ln in lines[:200]]
            specs.append(
                GeneratedFileSpec(
                    filename=fname,
                    columns=cols_out,
                    rows=rows_out,
                )
            )
        else:
            specs.append(GeneratedFileSpec(filename=fname, content=text))

    if not summary and specs:
        if len(specs) == 1:
            summary = f"I generated **{specs[0].filename}** and attached it below for download."
        else:
            names = ", ".join(f"**{s.filename}**" for s in specs)
            summary = f"I generated {len(specs)} files ({names}) and attached them below for download."

    return summary, specs


def extract_inline_pdf_source(prompt: str, intent: FileGenerationIntent) -> Optional[GeneratedFileSpec]:
    """Extracts user-pasted report/document content when a PDF prompt supplies the body directly.

    Allows generating a real formatted PDF locally even if no hosted AI provider is
    configured or if an upstream provider fails transiently.
    """
    if ".pdf" not in (intent.formats or []):
        return None
    raw = (prompt or "").strip()
    if ":" not in raw:
        return None
    header, body = raw.split(":", 1)
    body = body.strip()
    # Require substantial inline content so short requests still go through normal AI expansion
    if len(body) < 80:
        return None
    # Derive title from header instruction or first markdown heading
    heading_match = re.match(r"^#\s+(.+)$", body, re.MULTILINE)
    if heading_match:
        title = heading_match.group(1).strip()
    else:
        title = re.sub(
            r"^\s*(?:please\s+|can\s+you\s+)?(?:generate|create|make|convert|export|save|turn)\s+"
            r"(?:a\s+|an\s+|the\s+|this\s+)?(?:professional\s+|formatted\s+|clean\s+|downloadable\s+)?"
            r"(?:pdf(?:\s+document|\s+file|\s+report)?\s+(?:from|of|for)\s+(?:the\s+following\s+)?)?",
            "",
            header,
            flags=re.IGNORECASE,
        ).strip(" .,:;-")
        title = re.sub(r"\s+(?:into|to|as)\s+(?:a\s+)?pdf\b.*$", "", title, flags=re.IGNORECASE).strip(" .,:;-")
        title = title[:120] or "Document"

    filename = (
        intent.requested_filenames[0]
        if intent.requested_filenames and intent.requested_filenames[0].lower().endswith(".pdf")
        else _derive_default_filename(title, ".pdf")
    )
    return GeneratedFileSpec(
        filename=filename,
        title=title,
        subtitle="Formatted PDF Document",
        content=body,
    )

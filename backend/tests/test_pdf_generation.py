"""Focused tests for native PDF generation, formatting, security, and chat integration."""

import io

import pytest
from pypdf import PdfReader

from app.core.exceptions import ValidationError
from app.database.models import FileRecord
from app.services.file_generation_service import (
    MAX_DOCUMENT_CONTENT_CHARS,
    GeneratedFileSpec,
    file_generation_service,
    sanitize_generated_filename,
)
from tests.conftest import register_and_login


def _extract_pdf_text(pdf_bytes: bytes) -> tuple[int, str]:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    return len(reader.pages), "\n".join(p.extract_text() or "" for p in reader.pages)


def test_pdf_from_plain_text(client):
    headers, _ = register_and_login(client, "pdf_plain@example.com", "Plain PDF")
    resp = client.post(
        "/api/v1/files/generate",
        headers=headers,
        json={
            "files": [
                {
                    "filename": "Plain_Notes.pdf",
                    "title": "Plain Notes",
                    "content": "This is a simple plain-text explanation converted into a downloadable PDF document.",
                }
            ]
        },
    )
    assert resp.status_code == 201, resp.text
    meta = resp.json()["files"][0]
    dl = client.get(meta["download_url"], headers=headers)
    assert dl.status_code == 200
    assert dl.content.startswith(b"%PDF-")
    pages, text = _extract_pdf_text(dl.content)
    assert pages == 1
    assert "Plain Notes" in text
    assert "simple plain-text explanation" in text
    assert "Page 1 of 1" in text


def test_pdf_with_headings_and_lists(client):
    headers, _ = register_and_login(client, "pdf_lists@example.com", "Lists PDF")
    content = (
        "# System Overview\n\n"
        "## Core Objectives\n\n"
        "- Automate student attendance tracking\n"
        "- Generate fee invoices accurately\n\n"
        "### Implementation Steps\n\n"
        "1. Design the database schema\n"
        "2. Implement FastAPI endpoints\n"
        "3. Build the React dashboard\n"
    )
    resp = client.post(
        "/api/v1/files/generate",
        headers=headers,
        json={"files": [{"filename": "Overview.pdf", "content": content}]},
    )
    assert resp.status_code == 201, resp.text
    dl = client.get(resp.json()["files"][0]["download_url"], headers=headers)
    assert dl.status_code == 200
    _, text = _extract_pdf_text(dl.content)
    assert "System Overview" in text
    assert "Core Objectives" in text
    assert "Automate student attendance" in text
    assert "Implementation Steps" in text
    assert "Design the database schema" in text


def test_pdf_with_multipage_table_repeats_header(client):
    headers, _ = register_and_login(client, "pdf_table@example.com", "Table PDF")
    rows = "\n".join(
        f"| MOD-{i:02d} | Module {i} Description | Active |"
        for i in range(1, 55)
    )
    content = (
        "## Module Status Table\n\n"
        "| Code | Module | Status |\n"
        "| --- | --- | --- |\n"
        f"{rows}\n"
    )
    resp = client.post(
        "/api/v1/files/generate",
        headers=headers,
        json={"files": [{"filename": "Tables_Report.pdf", "title": "Tables Report", "content": content}]},
    )
    assert resp.status_code == 201, resp.text
    dl = client.get(resp.json()["files"][0]["download_url"], headers=headers)
    reader = PdfReader(io.BytesIO(dl.content))
    assert len(reader.pages) >= 2
    # Header row text should repeat on page 2
    p2_text = reader.pages[1].extract_text() or ""
    assert "Code" in p2_text
    assert "Module" in p2_text
    assert "Status" in p2_text


def test_pdf_with_code_blocks_never_executed(client):
    headers, _ = register_and_login(client, "pdf_code@example.com", "Code PDF")
    content = (
        "## API Handler Example\n\n"
        "```python\n"
        "import os\n"
        "raise RuntimeError('must never execute')\n"
        "def get_students():\n"
        "    return [{'id': 1, 'name': 'Alice'}]\n"
        "```\n"
    )
    resp = client.post(
        "/api/v1/files/generate",
        headers=headers,
        json={"files": [{"filename": "Code_Doc.pdf", "title": "Code Doc", "content": content}]},
    )
    assert resp.status_code == 201, resp.text
    dl = client.get(resp.json()["files"][0]["download_url"], headers=headers)
    assert dl.status_code == 200
    _, text = _extract_pdf_text(dl.content)
    assert "get_students" in text
    assert "must never execute" in text


def test_multipage_pdf_has_page_numbers_and_headers(client):
    headers, _ = register_and_login(client, "pdf_multi@example.com", "Multi PDF")
    sections = "\n\n".join(
        f"## Chapter {i}\n\n"
        + ("Detailed architectural analysis and module responsibilities for the School Management System. " * 12)
        for i in range(1, 10)
    )
    resp = client.post(
        "/api/v1/files/generate",
        headers=headers,
        json={
            "files": [
                {
                    "filename": "School_Management_System_Report.pdf",
                    "title": "School Management System Report",
                    "subtitle": "Technical Architecture & Specification",
                    "content": sections,
                }
            ]
        },
    )
    assert resp.status_code == 201, resp.text
    dl = client.get(resp.json()["files"][0]["download_url"], headers=headers)
    reader = PdfReader(io.BytesIO(dl.content))
    total = len(reader.pages)
    assert total >= 3
    p1 = reader.pages[0].extract_text() or ""
    p_last = reader.pages[-1].extract_text() or ""
    assert f"Page 1 of {total}" in p1
    assert f"Page {total} of {total}" in p_last
    assert "School Management System Report" in p_last


def test_empty_and_oversized_pdf_content_rejected(client):
    headers, _ = register_and_login(client, "pdf_invalid@example.com", "Invalid PDF")
    # Empty & whitespace-only content must return 400
    for bad_content in ("", "   \n\t  "):
        resp = client.post(
            "/api/v1/files/generate",
            headers=headers,
            json={"files": [{"filename": "empty.pdf", "content": bad_content}]},
        )
        assert resp.status_code == 400

    # Oversized document text rejected at service level
    with pytest.raises(ValidationError):
        file_generation_service.render_bytes(
            GeneratedFileSpec(filename="huge.pdf", content="A" * (MAX_DOCUMENT_CONTENT_CHARS + 10))
        )


def test_pdf_download_headers_and_ownership_isolation(client):
    ha, _ = register_and_login(client, "pdf_owner@example.com", "PDF Owner")
    hb, _ = register_and_login(client, "pdf_intruder@example.com", "PDF Intruder")

    gen = client.post(
        "/api/v1/files/generate",
        headers=ha,
        json={"files": [{"filename": "Private_Report.pdf", "content": "Confidential school budget data."}]},
    )
    assert gen.status_code == 201
    info = gen.json()["files"][0]
    url = info["download_url"]

    # Owner receives real PDF bytes with safe security headers
    ok = client.get(url, headers=ha)
    assert ok.status_code == 200
    assert ok.headers["content-type"].startswith("application/pdf")
    assert ok.headers["content-disposition"].startswith("attachment")
    assert ok.headers["x-content-type-options"] == "nosniff"
    assert ok.headers["content-security-policy"] == "sandbox"
    assert ok.content.startswith(b"%PDF-")

    # Unauthenticated -> 401; different user -> 404
    assert client.get(url).status_code == 401
    assert client.get(url, headers=hb).status_code == 404


def test_pdf_invalid_paths_and_filename_traversal_blocked(client):
    with pytest.raises(ValidationError):
        sanitize_generated_filename("../../secret.pdf")
    with pytest.raises(ValidationError):
        sanitize_generated_filename("..\\..\\windows\\system32\\evil.pdf")
    with pytest.raises(ValidationError):
        sanitize_generated_filename("payload.exe")

    headers, _ = register_and_login(client, "pdf_trav@example.com", "PDF Traversal")
    resp = client.post(
        "/api/v1/files/generate",
        headers=headers,
        json={"files": [{"filename": "../escape.pdf", "content": "blocked"}]},
    )
    assert resp.status_code == 400
    assert client.get("/api/v1/files/..%2F..%2Fetc%2Fpasswd/download", headers=headers).status_code in (400, 404)
    assert client.get("/api/v1/files/invalid$id/download", headers=headers).status_code == 400


def test_chat_pasted_report_generates_pdf_even_without_llm_provider(client, db_session):
    """When a user pastes a full report and no hosted LLM is configured, ASCEN Engine
    still generates a real, formatted, downloadable PDF locally and persists it in chat.
    """
    headers, _ = register_and_login(client, "pdf_local@example.com", "Local PDF")
    conv = client.post("/api/v1/conversations", headers=headers, json={"title": "SMS Report"}).json()
    report_body = (
        "# School Management System Technical Report\n\n"
        "## Architecture\n\n"
        "The system uses FastAPI for the backend REST API, SQLAlchemy with SQLite for persistence, "
        "and React + Vite + Tailwind CSS for the responsive web interface.\n\n"
        "## Modules\n\n"
        "- Admissions & Enrollment\n"
        "- Attendance & Timetables\n"
        "- Grading & Report Cards\n"
    )
    resp = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        headers=headers,
        json={
            "content": f"Generate a professional PDF from the following School Management System technical report:\n\n{report_body}"
        },
    )
    assert resp.status_code == 200, resp.text
    asst = resp.json()["assistant_message"]
    assert asst["status"] == "completed"
    assert len(asst["artifacts"]) == 1
    art = asst["artifacts"][0]
    assert art["type"] == "generated_file"
    assert art["extension"] == ".pdf"
    assert art["format"] == "PDF"

    # Linked in DB and survives reopening conversation
    rec = db_session.query(FileRecord).filter(FileRecord.id == art["file_id"]).first()
    assert rec is not None
    assert rec.conversation_id == conv["id"]
    assert rec.message_id == asst["id"]

    reloaded = client.get(f"/api/v1/conversations/{conv['id']}", headers=headers).json()
    assert reloaded["messages"][-1]["artifacts"][0]["file_id"] == art["file_id"]

    dl = client.get(art["download_url"], headers=headers)
    assert dl.status_code == 200
    _, text = _extract_pdf_text(dl.content)
    assert "School Management System Technical Report" in text
    assert "Admissions & Enrollment" in text

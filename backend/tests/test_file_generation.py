import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from xml.etree import ElementTree as ET

import pytest
from docx import Document as DocxDocument
from pypdf import PdfReader

from app.core.exceptions import ValidationError
from app.database.models import FileRecord, ModelConfiguration
from app.integrations.registry import provider_registry
from app.security.file_validation import resolve_user_storage_path, validate_upload
from app.services.file_generation_service import (
    GeneratedFileSpec,
    file_generation_service,
    sanitize_generated_filename,
    sanitize_zip_entry_path,
)
from app.services.file_intent import detect_file_generation_request
from tests.conftest import MockAIProvider, register_and_login


def _enable_mock_provider(db_session, restore_providers, reply_text: str) -> MockAIProvider:
    mock = MockAIProvider("openrouter", configured=True, reply_text=reply_text)
    restore_providers.register(mock)
    # Ensure enabled model entries exist for chat/reasoning/code
    for cap in ("chat", "reasoning", "code"):
        existing = (
            db_session.query(ModelConfiguration)
            .filter(
                ModelConfiguration.provider == "openrouter",
                ModelConfiguration.capability == cap,
            )
            .first()
        )
        if existing:
            existing.is_enabled = True
            existing.tier = "free"
    db_session.commit()
    return mock


def test_pdf_generation_single_and_multipage_verified_with_pypdf(client, db_session):
    headers, _ = register_and_login(client, "pdfuser@example.com", "PDF User")
    long_sections = "\n\n".join(
        f"## Section {i}: Machine Learning Topic {i}\n\n"
        f"This paragraph explains supervised learning, gradient descent, and evaluation metrics for section {i}. "
        "It wraps cleanly across lines and paginates properly across multiple pages.\n\n"
        f"- Key bullet A for section {i}\n- Key bullet B for section {i}\n\n"
        "```python\ndef train(data):\n    return sum(data) / max(len(data), 1)\n```\n\n"
        "| Metric | Value |\n| --- | --- |\n| Accuracy | 94.5% |\n| F1 Score | 0.93 |"
        for i in range(1, 10)
    )
    resp = client.post(
        "/api/v1/files/generate",
        headers=headers,
        json={
            "files": [
                {
                    "filename": "AI_Agent_Architecture.pdf",
                    "title": "AI Agent Architecture",
                    "subtitle": "Technical Overview & Design Patterns",
                    "content": long_sections,
                }
            ]
        },
    )
    assert resp.status_code == 201, resp.text
    meta = resp.json()["files"][0]
    assert meta["original_name"] == "AI_Agent_Architecture.pdf"
    assert meta["mime_type"] == "application/pdf"
    assert meta["metadata"]["page_count"] >= 2

    dl = client.get(meta["download_url"], headers=headers)
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("application/pdf")
    assert dl.headers["content-disposition"].startswith("attachment")
    assert dl.headers["x-content-type-options"] == "nosniff"
    assert dl.headers["content-security-policy"] == "sandbox"
    assert dl.content.startswith(b"%PDF-")

    reader = PdfReader(io.BytesIO(dl.content))
    assert len(reader.pages) >= 2
    full_text = "\n".join(p.extract_text() or "" for p in reader.pages)
    assert "AI Agent Architecture" in full_text
    assert "Section 1" in full_text
    assert "Accuracy" in full_text


def test_docx_generation_verified_with_python_docx(client):
    headers, _ = register_and_login(client, "docxuser@example.com", "DOCX User")
    md_body = (
        "## Overview\n\n"
        "This document contains **important** *project* documentation and `inline_code()`.\n\n"
        "- FastAPI backend\n"
        "- React + Vite frontend\n\n"
        "1. First milestone\n"
        "2. Second milestone\n\n"
        "| Module | Status |\n| --- | --- |\n| Auth | Complete |\n| Chat | Active |\n\n"
        "> Important architectural note.\n\n"
        "```python\nprint('hello')\n```"
    )
    resp = client.post(
        "/api/v1/files/generate",
        headers=headers,
        json={
            "files": [
                {
                    "filename": "Project_Documentation.docx",
                    "title": "Project Documentation",
                    "subtitle": "ASCEN Engine",
                    "content": md_body,
                }
            ]
        },
    )
    assert resp.status_code == 201, resp.text
    meta = resp.json()["files"][0]
    assert meta["mime_type"] == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

    dl = client.get(meta["download_url"], headers=headers)
    assert dl.status_code == 200
    doc = DocxDocument(io.BytesIO(dl.content))
    texts = "\n".join(p.text for p in doc.paragraphs)
    assert "Project Documentation" in texts
    assert "FastAPI backend" in texts
    assert len(doc.tables) == 1
    assert doc.tables[0].rows[0].cells[0].text == "Module"
    assert doc.tables[0].rows[1].cells[1].text == "Complete"


def test_xlsx_generation_100_students_and_formulas(client):
    headers, _ = register_and_login(client, "xlsxuser@example.com", "XLSX User")
    rows = [
        [f"S{i:03d}", f"Student {i}", 60 + (i % 41), i % 2 == 0]
        for i in range(1, 101)
    ]
    rows.append(["TOTAL", "Summary", "=AVERAGE(C2:C101)", True])
    # Unsafe formula must be neutralized to a string, never written as <f>
    rows.append(["SAFE", "FormulaCheck", "=WEBSERVICE(\"http://evil.local\")", False])

    resp = client.post(
        "/api/v1/files/generate",
        headers=headers,
        json={
            "files": [
                {
                    "filename": "students.xlsx",
                    "title": "Student Records",
                    "sheets": [
                        {
                            "name": "Students",
                            "columns": ["ID", "Name", "Score", "Active"],
                            "rows": rows,
                        },
                        {
                            "name": "Notes",
                            "columns": ["Key", "Value"],
                            "rows": [["Count", 100]],
                        },
                    ],
                }
            ]
        },
    )
    assert resp.status_code == 201, resp.text
    meta = resp.json()["files"][0]
    assert meta["metadata"]["sheet_count"] == 2
    assert meta["metadata"]["row_count"] == 103

    dl = client.get(meta["download_url"], headers=headers)
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    with zipfile.ZipFile(io.BytesIO(dl.content), "r") as zf:
        assert zf.testzip() is None
        names = set(zf.namelist())
        assert "xl/workbook.xml" in names
        assert "xl/worksheets/sheet1.xml" in names
        assert "xl/worksheets/sheet2.xml" in names
        assert "xl/sharedStrings.xml" in names
        sheet1_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "<f>AVERAGE(C2:C101)</f>" in sheet1_xml
        assert "<f>WEBSERVICE" not in sheet1_xml
        # Verify XML parses cleanly
        for n in names:
            if n.endswith((".xml", ".rels")):
                ET.fromstring(zf.read(n))


def test_pptx_generation_valid_ooxml_slides(client):
    headers, _ = register_and_login(client, "pptxuser@example.com", "PPTX User")
    resp = client.post(
        "/api/v1/files/generate",
        headers=headers,
        json={
            "files": [
                {
                    "filename": "AI_Presentation.pptx",
                    "title": "Artificial Intelligence",
                    "subtitle": "Concepts & Applications",
                    "slides": [
                        {"title": "Artificial Intelligence", "subtitle": "A Modern Overview", "bullets": []},
                        {"title": "Core Pillars", "bullets": ["Machine Learning", "Deep Learning", "NLP"]},
                        {"title": "Use Cases", "bullets": ["Healthcare", "Finance", "Robotics"]},
                    ],
                }
            ]
        },
    )
    assert resp.status_code == 201, resp.text
    meta = resp.json()["files"][0]
    assert meta["metadata"]["slide_count"] == 3
    dl = client.get(meta["download_url"], headers=headers)
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    )
    with zipfile.ZipFile(io.BytesIO(dl.content), "r") as zf:
        assert zf.testzip() is None
        names = set(zf.namelist())
        for i in (1, 2, 3):
            assert f"ppt/slides/slide{i}.xml" in names
        slide2 = zf.read("ppt/slides/slide2.xml").decode("utf-8")
        assert "Core Pillars" in slide2
        assert "Machine Learning" in slide2
        for n in names:
            if n.endswith((".xml", ".rels")):
                ET.fromstring(zf.read(n))


def test_csv_txt_md_json_and_code_files_generation(client):
    headers, _ = register_and_login(client, "multi@example.com", "Multi User")
    resp = client.post(
        "/api/v1/files/generate",
        headers=headers,
        json={
            "files": [
                {"filename": "data.csv", "columns": ["name", "score"], "rows": [["Alice", 95], ["Bob", 88]]},
                {"filename": "notes.txt", "content": "Plain text note"},
                {"filename": "guide.md", "content": "# Guide\n\nMarkdown body"},
                {"filename": "config.json", "content": {"env": "local", "debug": False}},
                {"filename": "helper.py", "content": "def add(a, b):\n    return a + b\n"},
                {"filename": "app.js", "content": "export const greet = (n) => `Hi ${n}`;\n"},
                {"filename": "page.html", "content": "<!DOCTYPE html><html><body><h1>Hi</h1></body></html>"},
                {"filename": "styles.css", "content": "body { margin: 0; color: #111; }"},
            ]
        },
    )
    assert resp.status_code == 201, resp.text
    files = resp.json()["files"]
    assert len(files) == 8
    by_name = {f["original_name"]: f for f in files}

    assert by_name["data.csv"]["mime_type"] == "text/csv"
    assert by_name["notes.txt"]["mime_type"] == "text/plain"
    assert by_name["guide.md"]["mime_type"] == "text/markdown"
    assert by_name["config.json"]["mime_type"] == "application/json"
    assert by_name["helper.py"]["mime_type"] == "text/x-python"
    assert by_name["helper.py"]["metadata"]["syntax_valid"] is True
    assert by_name["app.js"]["mime_type"] == "application/javascript"
    assert by_name["page.html"]["mime_type"] == "text/html"
    assert by_name["styles.css"]["mime_type"] == "text/css"

    # HTML & JS must always be served as sandboxed attachment downloads
    html_dl = client.get(by_name["page.html"]["download_url"], headers=headers)
    assert html_dl.status_code == 200
    assert html_dl.headers["content-disposition"].startswith("attachment")
    assert html_dl.headers["content-security-policy"] == "sandbox"

    csv_dl = client.get(by_name["data.csv"]["download_url"], headers=headers)
    assert "Alice,95" in csv_dl.text

    # Invalid JSON must be rejected with 400
    bad = client.post(
        "/api/v1/files/generate",
        headers=headers,
        json={"files": [{"filename": "broken.json", "content": "{not valid json"}]},
    )
    assert bad.status_code == 400


def test_zip_project_package_excludes_secrets_and_caches_and_adds_readme(client):
    headers, _ = register_and_login(client, "zipuser@example.com", "ZIP User")
    resp = client.post(
        "/api/v1/files/generate",
        headers=headers,
        json={
            "files": [
                {
                    "filename": "my_python_app.zip",
                    "title": "My Python App",
                    "files": [
                        {"path": "backend/main.py", "content": "print('backend')\n"},
                        {"path": "frontend/index.html", "content": "<h1>Frontend</h1>\n"},
                        {"path": "backend/.env", "content": "SECRET=leaked"},
                        {"path": "backend/.env.example", "content": "SECRET=change-me\n"},
                        {"path": "node_modules/pkg/index.js", "content": "module.exports={};"},
                        {"path": ".venv/bin/python", "content": "ignored"},
                        {"path": "__pycache__/main.cpython-312.pyc", "content": "ignored"},
                        {"path": "credentials.json", "content": "{\"key\":\"secret\"}"},
                    ],
                }
            ]
        },
    )
    assert resp.status_code == 201, resp.text
    meta = resp.json()["files"][0]
    dl = client.get(meta["download_url"], headers=headers)
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("application/zip")

    with zipfile.ZipFile(io.BytesIO(dl.content), "r") as zf:
        assert zf.testzip() is None
        names = set(zf.namelist())
        assert "my_python_app/backend/main.py" in names
        assert "my_python_app/frontend/index.html" in names
        assert "my_python_app/backend/.env.example" in names
        assert "my_python_app/README.md" in names
        assert not any(n.endswith("/.env") for n in names)
        assert not any("node_modules" in n for n in names)
        assert not any(".venv" in n for n in names)
        assert not any("__pycache__" in n for n in names)
        assert not any("credentials.json" in n for n in names)


def test_path_traversal_and_zip_slip_protection(client):
    with pytest.raises(ValidationError):
        sanitize_generated_filename("../../etc/passwd.pdf")
    with pytest.raises(ValidationError):
        sanitize_generated_filename("evil.exe")
    with pytest.raises(ValidationError):
        sanitize_zip_entry_path("../outside.py")
    with pytest.raises(ValidationError):
        sanitize_zip_entry_path("/etc/shadow")
    with pytest.raises(ValidationError):
        sanitize_zip_entry_path("C:\\Windows\\System32\\cmd.exe")
    with pytest.raises(ValidationError):
        sanitize_zip_entry_path("bin/malware.bat")

    # Upload security must remain intact (code uploads still blocked)
    with pytest.raises(ValidationError):
        validate_upload("script.py", "text/x-python", b"print(1)")

    headers, _ = register_and_login(client, "secuser@example.com", "Sec User")
    bad_id = client.get("/api/v1/files/..%2F..%2Fetc%2Fpasswd/download", headers=headers)
    assert bad_id.status_code in (400, 404)
    bad_id2 = client.get("/api/v1/files/bad;id!/download", headers=headers)
    assert bad_id2.status_code == 400


def test_download_auth_ownership_and_metadata_privacy(client):
    ha, _ = register_and_login(client, "owner_fg@example.com", "Owner")
    hb, _ = register_and_login(client, "other_fg@example.com", "Other")

    gen = client.post(
        "/api/v1/files/generate",
        headers=ha,
        json={"files": [{"filename": "secret_notes.txt", "content": "Private owner data"}]},
    )
    assert gen.status_code == 201
    fid = gen.json()["files"][0]["id"]
    dl_url = gen.json()["files"][0]["download_url"]

    # Unauthenticated -> 401
    assert client.get(dl_url).status_code == 401
    # Different user -> 404
    assert client.get(dl_url, headers=hb).status_code == 404
    assert client.get(f"/api/v1/files/{fid}/metadata", headers=hb).status_code == 404
    # Owner -> 200 and no filesystem path exposed in metadata
    ok = client.get(dl_url, headers=ha)
    assert ok.status_code == 200
    assert "Private owner data" in ok.text
    meta = client.get(f"/api/v1/files/{fid}/metadata", headers=ha).json()
    assert "stored_name" not in meta
    assert "storage_path" not in meta


def test_chat_orchestrator_nl_file_generation_persistence_and_conversation_zip(
    client, db_session, restore_providers
):
    headers, _ = register_and_login(client, "chatuser@example.com", "Chat User")
    me = client.get("/api/v1/auth/me", headers=headers).json()

    pdf_json = json.dumps(
        {
            "summary": "I created a PDF report on Machine Learning.",
            "files": [
                {
                    "filename": "ML_Report.pdf",
                    "title": "Machine Learning Report",
                    "subtitle": "Executive Summary",
                    "content": "## Introduction\n\nMachine learning enables systems to learn from data.\n\n- Supervised\n- Unsupervised",
                }
            ],
        }
    )
    _enable_mock_provider(db_session, restore_providers, pdf_json)

    conv = client.post("/api/v1/conversations", headers=headers, json={"title": "Files Chat"}).json()
    msg_resp = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        headers=headers,
        json={"content": "Generate a PDF report on machine learning."},
    )
    assert msg_resp.status_code == 200, msg_resp.text
    asst = msg_resp.json()["assistant_message"]
    assert asst["status"] == "completed"
    assert len(asst["artifacts"]) == 1
    art = asst["artifacts"][0]
    assert art["type"] == "generated_file"
    assert art["filename"] == "ML_Report.pdf"
    assert art["extension"] == ".pdf"

    # Verify FileRecord links to conversation_id and message_id
    rec = db_session.query(FileRecord).filter(FileRecord.id == art["file_id"]).first()
    assert rec is not None
    assert rec.conversation_id == conv["id"]
    assert rec.message_id == asst["id"]

    # Reopen conversation and confirm attachment persists
    reloaded = client.get(f"/api/v1/conversations/{conv['id']}", headers=headers).json()
    reloaded_asst = [m for m in reloaded["messages"] if m["role"] == "assistant"][-1]
    assert reloaded_asst["artifacts"][0]["file_id"] == art["file_id"]

    # Generate a second file (raw markdown fallback without JSON)
    _enable_mock_provider(db_session, restore_providers, "# AI Notes\n\nPlain markdown reply converted to text.")
    msg2 = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        headers=headers,
        json={"content": "Create a text file summary.txt with AI notes."},
    )
    assert msg2.status_code == 200
    assert msg2.json()["assistant_message"]["artifacts"][0]["filename"] == "summary.txt"

    # Ask to ZIP all files created in this conversation (no LLM call required!)
    mock_fail = _enable_mock_provider(db_session, restore_providers, "SHOULD NOT BE CALLED")
    zip_resp = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        headers=headers,
        json={"content": "Generate a ZIP file containing all the files created in this conversation."},
    )
    assert zip_resp.status_code == 200, zip_resp.text
    assert len(mock_fail.calls) == 0
    zip_art = zip_resp.json()["assistant_message"]["artifacts"][0]
    assert zip_art["extension"] == ".zip"

    dl_zip = client.get(zip_art["download_url"], headers=headers)
    assert dl_zip.status_code == 200
    with zipfile.ZipFile(io.BytesIO(dl_zip.content), "r") as zf:
        assert zf.testzip() is None
        names = set(zf.namelist())
        assert "ML_Report.pdf" in names
        assert "summary.txt" in names
        assert "README.md" in names

    # Conversation files endpoint lists all generated files
    conv_files = client.get(f"/api/v1/files/conversation/{conv['id']}", headers=headers)
    assert conv_files.status_code == 200
    assert len(conv_files.json()) == 3

    # Verify PDF bytes downloaded from chat are valid PDF
    pdf_dl = client.get(art["download_url"], headers=headers)
    assert pdf_dl.status_code == 200
    assert PdfReader(io.BytesIO(pdf_dl.content)).pages[0].extract_text().find("Machine Learning") >= 0


def test_intent_detection_distinguishes_questions_from_generation():
    assert detect_file_generation_request("What is a PDF file?") is None
    assert detect_file_generation_request("How do I create an Excel sheet in Python?") is None
    assert detect_file_generation_request("Explain PowerPoint design best practices") is None
    assert detect_file_generation_request("Generate a beautiful image of mountains") is None

    i_pdf = detect_file_generation_request("Generate a PDF report on machine learning.")
    assert i_pdf is not None and ".pdf" in i_pdf.formats
    i_docx = detect_file_generation_request("Create a Word document containing my project documentation.")
    assert i_docx is not None and ".docx" in i_docx.formats
    i_xlsx = detect_file_generation_request("Create an Excel sheet with 100 sample student records.")
    assert i_xlsx is not None and ".xlsx" in i_xlsx.formats and i_xlsx.row_count_hint == 100
    i_pptx = detect_file_generation_request("Generate a PowerPoint presentation about artificial intelligence.")
    assert i_pptx is not None and ".pptx" in i_pptx.formats
    i_proj = detect_file_generation_request(
        "Create a Python project with frontend and backend folders and package everything into ZIP."
    )
    assert i_proj is not None and i_proj.is_project_zip is True
    i_czip = detect_file_generation_request(
        "Generate a ZIP file containing all the files created in this conversation."
    )
    assert i_czip is not None and i_czip.is_conversation_zip is True


def test_batch_failure_cleans_up_partial_files(db_session, client):
    headers, _ = register_and_login(client, "cleanup_b@example.com", "Cleanup Batch")
    me = client.get("/api/v1/auth/me", headers=headers).json()

    with pytest.raises(ValidationError):
        file_generation_service.create_files(
            db_session,
            user_id=me["id"],
            specs=[
                GeneratedFileSpec(filename="first_ok.txt", content="temporary content"),
                GeneratedFileSpec(filename="bad.exe", content="blocked"),
            ],
        )

    assert db_session.query(FileRecord).filter(FileRecord.user_id == me["id"]).count() == 0


def test_expired_and_orphaned_file_cleanup_isolated_per_user(db_session, client):
    ha, _ = register_and_login(client, "clean_a@example.com", "Clean A")
    hb, _ = register_and_login(client, "clean_b@example.com", "Clean B")
    me_a = client.get("/api/v1/auth/me", headers=ha).json()
    me_b = client.get("/api/v1/auth/me", headers=hb).json()

    # Create one old generated file for A, one fresh file for A, and one old file for B
    rec_old_a, _ = file_generation_service.create_file(
        db_session, user_id=me_a["id"], spec=GeneratedFileSpec(filename="old_a.txt", content="old")
    )
    rec_fresh_a, _ = file_generation_service.create_file(
        db_session, user_id=me_a["id"], spec=GeneratedFileSpec(filename="fresh_a.txt", content="new")
    )
    rec_old_b, _ = file_generation_service.create_file(
        db_session, user_id=me_b["id"], spec=GeneratedFileSpec(filename="old_b.txt", content="old b")
    )
    old_ts = datetime.now(timezone.utc) - timedelta(days=45)
    rec_old_a.created_at = old_ts
    rec_old_b.created_at = old_ts
    db_session.commit()

    # Leftover temp file in A's directory
    tmp_path = resolve_user_storage_path(me_a["id"], ".tmp_leftover.pdf")
    tmp_path.write_bytes(b"partial")

    # Dry run first
    dry = client.post("/api/v1/files/cleanup", headers=ha, json={"max_age_days": 30, "dry_run": True}).json()
    assert dry["removed_records"] == 1
    assert dry["removed_orphan_files"] == 1
    assert tmp_path.exists()

    # Real cleanup removes ONLY A's expired record and orphan temp file
    real = client.post("/api/v1/files/cleanup", headers=ha, json={"max_age_days": 30, "dry_run": False}).json()
    assert real["removed_records"] == 1
    assert real["removed_orphan_files"] == 1
    assert not tmp_path.exists()
    assert db_session.query(FileRecord).filter(FileRecord.id == rec_fresh_a.id).first() is not None
    assert db_session.query(FileRecord).filter(FileRecord.id == rec_old_a.id).first() is None
    assert db_session.query(FileRecord).filter(FileRecord.id == rec_old_b.id).first() is not None


def test_package_as_zip_bundles_multiple_generated_formats(client):
    headers, _ = register_and_login(client, "bundle_fmt@example.com", "Bundle User")
    resp = client.post(
        "/api/v1/files/generate",
        headers=headers,
        json={
            "package_as_zip": True,
            "zip_filename": "report_pack.zip",
            "files": [
                {"filename": "summary.pdf", "title": "Summary", "content": "PDF body text."},
                {"filename": "metrics.csv", "columns": ["k", "v"], "rows": [["users", 42]]},
                {"filename": "app.py", "content": "def main():\n    return 42\n"},
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    meta = resp.json()["files"][0]
    assert meta["original_name"] == "report_pack.zip"
    dl = client.get(meta["download_url"], headers=headers)
    assert dl.status_code == 200
    with zipfile.ZipFile(io.BytesIO(dl.content), "r") as zf:
        assert zf.testzip() is None
        names = set(zf.namelist())
        assert "report_pack/summary.pdf" in names
        assert "report_pack/metrics.csv" in names
        assert "report_pack/app.py" in names
        assert "report_pack/README.md" in names
        assert zf.read("report_pack/summary.pdf").startswith(b"%PDF-")


def test_empty_conversation_zip_returns_honest_message(client, db_session, restore_providers):
    headers, _ = register_and_login(client, "emptyzip@example.com", "Empty Zip")
    conv = client.post("/api/v1/conversations", headers=headers, json={"title": "Empty"}).json()
    resp = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        headers=headers,
        json={"content": "Generate a ZIP file containing all the files created in this conversation."},
    )
    assert resp.status_code == 200, resp.text
    asst = resp.json()["assistant_message"]
    assert asst["status"] == "completed"
    assert asst["artifacts"] == []
    assert "no generated files" in asst["content"].lower()


def test_convert_text_to_pdf_uses_conversation_context(client, db_session, restore_providers):
    headers, _ = register_and_login(client, "convpdf@example.com", "Convert PDF")
    mock = _enable_mock_provider(
        db_session,
        restore_providers,
        json.dumps(
            {
                "summary": "Converted your text into a PDF.",
                "files": [
                    {
                        "filename": "Converted_Notes.pdf",
                        "title": "Converted Notes",
                        "content": "Quarterly roadmap notes for Q1 launch.",
                    }
                ],
            }
        ),
    )
    conv = client.post("/api/v1/conversations", headers=headers, json={"title": "Convert"}).json()
    resp = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        headers=headers,
        json={"content": "Convert this text into a PDF: Quarterly roadmap notes for Q1 launch."},
    )
    assert resp.status_code == 200, resp.text
    assert len(mock.calls) == 1
    art = resp.json()["assistant_message"]["artifacts"][0]
    assert art["filename"] == "Converted_Notes.pdf"
    dl = client.get(art["download_url"], headers=headers)
    assert dl.status_code == 200
    assert "Quarterly roadmap notes" in PdfReader(io.BytesIO(dl.content)).pages[0].extract_text()

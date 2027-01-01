"""Comprehensive tests for Universal AI Document Generation, Previews, Security & Workspace integration."""

from __future__ import annotations

import io
import json
import logging
import zipfile

import pytest
from defusedxml import ElementTree as DefusedET
from docx import Document as DocxDocument
from pypdf import PdfReader

from app.agent.workspace_tools import WorkspaceOverlay, WorkspaceToolExecutor
from app.core.exceptions import ValidationError
from app.database.models import CodeWorkspace, FileRecord, ModelConfiguration
from app.services.file_generation_service import (
    MAX_DOCUMENT_CONTENT_CHARS,
    GeneratedFileSpec,
    file_generation_service,
)
from app.services.file_intent import detect_file_generation_request
from tests.conftest import MockAIProvider, register_and_login


def _enable_mock_provider(db_session, restore_providers, reply_text: str) -> MockAIProvider:
    mock = MockAIProvider("gemini", configured=True, reply_text=reply_text)
    restore_providers.register(mock)
    for cap in ("chat", "reasoning", "code"):
        row = (
            db_session.query(ModelConfiguration)
            .filter(
                ModelConfiguration.provider == "gemini",
                ModelConfiguration.capability == cap,
            )
            .first()
        )
        if row:
            row.is_enabled = True
            row.tier = "free"
            row.priority = 0
    db_session.commit()
    return mock


def test_explain_plus_generate_intent_detection():
    # Exact prompt from specification MUST be detected
    p1 = "Explain Machine Learning with headings, bullet points, examples, and a conclusion. Generate a PDF."
    i1 = detect_file_generation_request(p1)
    assert i1 is not None and ".pdf" in i1.formats

    # Other explain/describe/compare + generation clause variants
    assert ".docx" in detect_file_generation_request("Explain Python OOP. Export as DOCX.").formats
    assert ".pptx" in detect_file_generation_request("Describe RAG architecture. Create a PowerPoint presentation.").formats
    assert ".xlsx" in detect_file_generation_request("Compare SQL vs NoSQL and save to Excel.").formats
    assert ".csv" in detect_file_generation_request("Explain HTTP status codes. Generate a CSV file.").formats
    assert ".md" in detect_file_generation_request("Describe FastAPI routing. Save as a Markdown file.").formats

    # Pure conceptual questions MUST still NOT hijack chat
    assert detect_file_generation_request("Explain Machine Learning with headings and examples.") is None
    assert detect_file_generation_request("What is a PDF file?") is None
    assert detect_file_generation_request("Compare SQL vs NoSQL databases.") is None
    assert detect_file_generation_request("How do I generate a DOCX in Python?") is None


def test_end_to_end_explain_ml_pdf_via_gemini_chat(client, db_session, restore_providers):
    headers, _ = register_and_login(client, "ml_pdf@example.com", "ML User")
    ml_json = json.dumps({
        "summary": "I've created your Machine Learning PDF successfully.",
        "files": [{
            "filename": "Machine_Learning_Guide.pdf",
            "title": "Machine Learning Guide",
            "subtitle": "Concepts, Examples & Conclusion",
            "content": (
                "## Introduction\n\n"
                "**Machine Learning** enables systems to learn patterns from *data* using `fit()` and `predict()`.\n\n"
                "## Key Types\n\n"
                "- **Supervised Learning**: labeled training data\n"
                "  - Classification (spam detection)\n"
                "  - Regression (housing price estimates)\n"
                "- **Unsupervised Learning**: discovering structure without labels\n\n"
                "#### Code Example\n\n"
                "```python\nscores = [0.88, 0.91, 0.94]\nprint(sum(scores) / len(scores))\n```\n\n"
                "## Comparison Table\n\n"
                "| Paradigm | Labels Required | Example |\n"
                "| --- | --- | --- |\n"
                "| Supervised | Yes | Fraud detection |\n"
                "| Unsupervised | No | Customer clustering |\n\n"
                "## Conclusion\n\n"
                "Machine learning provides practical tools when rules are hard to hand-code."
            ),
        }],
    })
    mock = _enable_mock_provider(db_session, restore_providers, ml_json)

    conv = client.post("/api/v1/conversations", headers=headers, json={"title": "ML Chat"}).json()
    resp = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        headers=headers,
        json={
            "content": "Explain Machine Learning with headings, bullet points, examples, and a conclusion. Generate a PDF."
        },
    )
    assert resp.status_code == 200, resp.text
    assert len(mock.calls) == 1
    asst = resp.json()["assistant_message"]
    assert asst["status"] == "completed"
    assert len(asst["artifacts"]) == 1
    art = asst["artifacts"][0]
    assert art["type"] == "generated_file"
    assert art["extension"] == ".pdf"
    assert art["preview_url"] == f"/api/v1/files/{art['file_id']}/preview"

    # Detail endpoint works
    detail = client.get(f"/api/v1/files/{art['file_id']}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["original_name"] == "Machine_Learning_Guide.pdf"

    # Preview endpoint works safely
    prev = client.get(art["preview_url"], headers=headers)
    assert prev.status_code == 200
    assert prev.headers["x-content-type-options"] == "nosniff"
    assert prev.headers["cache-control"] == "no-store"
    assert prev.json()["preview"]["kind"] == "pdf"
    assert "Machine Learning" in prev.json()["preview"]["text_excerpt"]

    # Download returns valid PDF with expected text & bold/italic/code fonts
    dl = client.get(art["download_url"], headers=headers)
    assert dl.status_code == 200
    assert dl.content.startswith(b"%PDF-")
    reader = PdfReader(io.BytesIO(dl.content))
    full_text = "\n".join(p.extract_text() or "" for p in reader.pages)
    assert "Machine Learning" in full_text
    assert "Supervised Learning" in full_text
    assert "Conclusion" in full_text


def test_all_eight_formats_generation_and_preview(client):
    headers, _ = register_and_login(client, "all8@example.com", "All Formats")
    resp = client.post(
        "/api/v1/files/generate",
        headers=headers,
        json={
            "files": [
                {
                    "filename": "doc.pdf",
                    "title": "PDF Title",
                    "content": "## Overview\n\nParagraph with **bold** and *italic* and `code`.",
                },
                {
                    "filename": "doc.docx",
                    "title": "DOCX Title",
                    "content": "## Section\n\nBody\x07 text with control char stripped.\n\n- Bullet 1\n\n| A | B |\n| --- | --- |\n| 1 | 2 |",
                },
                {
                    "filename": "deck.pptx",
                    "title": "Deck Title",
                    "slides": [
                        {"title": "Deck Title", "subtitle": "Intro", "bullets": []},
                        {
                            "title": "Long Slide",
                            "bullets": [f"Point {i}" for i in range(1, 13)],
                            "table": [["Col1", "Col2"], ["Val1", "Val2"]],
                        },
                        {
                            "title": "Code Slide",
                            "bullets": ["Example snippet"],
                            "code": "print('hello')",
                        },
                    ],
                },
                {
                    "filename": "sheet.xlsx",
                    "title": "Workbook",
                    "sheets": [
                        {"name": "Sales", "columns": ["Item", "Amount"], "rows": [["Widget", 100], ["Total", "=SUM(B2:B2)"]]},
                        {"name": "Meta", "columns": ["Key", "Value"], "rows": [["Version", "1.0"]]},
                    ],
                },
                {
                    "filename": "table.csv",
                    "columns": ["Name", "Role"],
                    "rows": [["Alice", "Engineer"], ["Bob", "Designer"]],
                },
                {"filename": "notes.txt", "content": "Hello plain text world."},
                {"filename": "readme.md", "content": "# Heading\n\nMarkdown **bold** item."},
                {
                    "filename": "bundle.zip",
                    "title": "Bundle",
                    "files": [
                        {"path": "src/app.py", "content": "print('ok')\n"},
                        {"path": "docs/info.md", "content": "# Info\n"},
                    ],
                },
            ]
        },
    )
    assert resp.status_code == 201, resp.text
    files = {f["original_name"]: f for f in resp.json()["files"]}
    assert len(files) == 8

    # Verify PPTX auto-split >8 bullets into continuation slide (1 title + 2 long + 1 code = 4 slides)
    assert files["deck.pptx"]["metadata"]["slide_count"] == 4

    # Verify real DOCX opens cleanly with python-docx
    docx_dl = client.get(files["doc.docx"]["download_url"], headers=headers)
    docx_obj = DocxDocument(io.BytesIO(docx_dl.content))
    assert any("control char stripped" in p.text for p in docx_obj.paragraphs)

    # Verify preview endpoint for ALL 8 formats
    expected_kinds = {
        "doc.pdf": "pdf",
        "doc.docx": "docx",
        "deck.pptx": "pptx",
        "sheet.xlsx": "xlsx",
        "table.csv": "csv",
        "notes.txt": "text",
        "readme.md": "markdown",
        "bundle.zip": "zip",
    }
    for fname, expected_kind in expected_kinds.items():
        rec = files[fname]
        pv = client.get(f"/api/v1/files/{rec['id']}/preview", headers=headers)
        assert pv.status_code == 200, f"Preview failed for {fname}: {pv.text}"
        body = pv.json()
        assert body["preview"]["kind"] == expected_kind
        assert "stored_name" not in body
        assert "storage_path" not in body

    # Spot-check structured preview payloads
    pptx_pv = client.get(f"/api/v1/files/{files['deck.pptx']['id']}/preview", headers=headers).json()["preview"]
    assert pptx_pv["slide_count"] == 4
    assert any("(cont.)" in s["title"] for s in pptx_pv["slides"])

    xlsx_pv = client.get(f"/api/v1/files/{files['sheet.xlsx']['id']}/preview", headers=headers).json()["preview"]
    assert xlsx_pv["sheet_count"] == 2
    assert xlsx_pv["sheet_names"] == ["Sales", "Meta"]
    assert xlsx_pv["sheets"][0]["columns"] == ["Item", "Amount"]

    docx_pv = client.get(f"/api/v1/files/{files['doc.docx']['id']}/preview", headers=headers).json()["preview"]
    assert docx_pv["table_count"] == 1
    assert any(b["type"] == "table" for b in docx_pv["blocks"])

    csv_pv = client.get(f"/api/v1/files/{files['table.csv']['id']}/preview", headers=headers).json()["preview"]
    assert csv_pv["columns"] == ["Name", "Role"]
    assert len(csv_pv["rows"]) == 2

    zip_pv = client.get(f"/api/v1/files/{files['bundle.zip']['id']}/preview", headers=headers).json()["preview"]
    assert zip_pv["file_count"] >= 3
    assert any(e["path"].endswith("src/app.py") for e in zip_pv["entries"])

    # Verify PPTX and XLSX OOXML parse cleanly with defusedxml
    for ooxml_name in ("deck.pptx", "sheet.xlsx"):
        raw = client.get(files[ooxml_name]["download_url"], headers=headers).content
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            for part in zf.namelist():
                if part.endswith((".xml", ".rels")):
                    DefusedET.fromstring(zf.read(part))


def test_security_auth_idor_cross_workspace_and_invalid_inputs(client, db_session):
    ha, _ = register_and_login(client, "sec_a@example.com", "User A")
    hb, _ = register_and_login(client, "sec_b@example.com", "User B")
    me_a = client.get("/api/v1/auth/me", headers=ha).json()
    me_b = client.get("/api/v1/auth/me", headers=hb).json()

    # Create workspace owned by A
    ws_a = CodeWorkspace(user_id=me_a["id"], name="WS_A", file_manifest_json=[])
    db_session.add(ws_a)
    db_session.commit()
    db_session.refresh(ws_a)

    # User B cannot generate into User A's workspace
    bad_ws = client.post(
        "/api/v1/files/generate",
        headers=hb,
        json={"workspace_id": ws_a.id, "files": [{"filename": "x.txt", "content": "hack"}]},
    )
    assert bad_ws.status_code == 404

    # User A generates a workspace-linked file and an HTML file
    ok = client.post(
        "/api/v1/files/generate",
        headers=ha,
        json={
            "workspace_id": ws_a.id,
            "files": [
                {"filename": "secret_ws.pdf", "content": "Workspace confidential data."},
                {"filename": "xss.html", "content": "<script>alert('xss')</script>"},
            ],
        },
    )
    assert ok.status_code == 201
    ws_file, html_file = ok.json()["files"]
    assert ws_file["workspace_id"] == ws_a.id

    # Cross-user IDOR attempts blocked on get, preview, download, delete
    for url in (
        f"/api/v1/files/{ws_file['id']}",
        f"/api/v1/files/{ws_file['id']}/preview",
        f"/api/v1/files/{ws_file['id']}/download",
    ):
        assert client.get(url).status_code == 401
        assert client.get(url, headers=hb).status_code == 404
    assert client.delete(f"/api/v1/files/{ws_file['id']}", headers=hb).status_code == 404

    # HTML preview returns raw code JSON, never executable HTML, and download is sandboxed attachment
    html_pv = client.get(f"/api/v1/files/{html_file['id']}/preview", headers=ha)
    assert html_pv.status_code == 200
    assert html_pv.headers["content-type"].startswith("application/json")
    assert html_pv.json()["preview"]["kind"] == "code"
    html_dl = client.get(f"/api/v1/files/{html_file['id']}/download", headers=ha)
    assert html_dl.headers["content-disposition"].startswith("attachment")
    assert html_dl.headers["content-security-policy"] == "sandbox"

    # Cross-workspace check also protects a file if user_id ever mismatched workspace owner
    orphan_rec = db_session.query(FileRecord).filter(FileRecord.id == ws_file["id"]).first()
    ws_b = CodeWorkspace(user_id=me_b["id"], name="WS_B", file_manifest_json=[])
    db_session.add(ws_b)
    db_session.commit()
    orphan_rec.workspace_id = ws_b.id
    db_session.commit()
    assert client.get(f"/api/v1/files/{ws_file['id']}/preview", headers=ha).status_code == 404
    assert client.get(f"/api/v1/files/{ws_file['id']}/download", headers=ha).status_code == 404

    # Unsupported format & empty/oversized content rejected
    assert client.post("/api/v1/files/generate", headers=ha, json={"files": [{"filename": "bad.exe", "content": "nope"}]}).status_code == 400
    assert client.post("/api/v1/files/generate", headers=ha, json={"files": [{"filename": "empty.txt", "content": "   "}]}).status_code == 400
    with pytest.raises(ValidationError):
        file_generation_service.render_bytes(GeneratedFileSpec(filename="huge.pdf", content="X" * (MAX_DOCUMENT_CONTENT_CHARS + 5)))


@pytest.mark.asyncio
async def test_workspace_generate_document_tool_stages_without_overwriting(db_session, client):
    headers, _ = register_and_login(client, "ws_doc_tool@example.com", "WS Tool User")
    me = client.get("/api/v1/auth/me", headers=headers).json()

    ws = CodeWorkspace(user_id=me["id"], name="DemoWS", file_manifest_json=[])
    db_session.add(ws)
    db_session.commit()
    db_session.refresh(ws)

    overlay = WorkspaceOverlay({"existing.md": "# Original Content\n"})
    executor = WorkspaceToolExecutor(ws, overlay, user_id=me["id"], db=db_session)

    # 1. Generate DOCX downloadable artifact linked to workspace_id
    res_docx = await executor.execute(
        "generate_document",
        {
            "filename": "Architecture_Spec.docx",
            "title": "Architecture Spec",
            "content": "## Overview\n\nSystem architecture summary.",
        },
    )
    assert res_docx["ok"] is True
    assert res_docx["extension"] == ".docx"
    rec = db_session.query(FileRecord).filter(FileRecord.id == res_docx["file_id"]).first()
    assert rec is not None and rec.workspace_id == ws.id
    assert len(overlay.generated_artifacts) == 1

    # 2. Save new Markdown doc to workspace -> staged safely in overlay (Changes Review)
    res_md = await executor.execute(
        "generate_document",
        {
            "filename": "API_NOTES.md",
            "content": "# API Notes\n\nGenerated safely.",
            "save_to_workspace": True,
        },
    )
    assert res_md["ok"] is True
    assert res_md["staged_workspace_path"] == "API_NOTES.md"
    assert "API_NOTES.md" in overlay.edits

    # 3. Attempt to overwrite existing.md without overwrite=true -> refused safely
    res_refused = await executor.execute(
        "generate_document",
        {
            "filename": "existing.md",
            "content": "# Overwritten?",
            "save_to_workspace": True,
        },
    )
    assert res_refused["ok"] is True
    assert "workspace_warning" in res_refused
    assert overlay.current_files()["existing.md"] == "# Original Content\n"
    assert "existing.md" not in overlay.edits


def test_audit_log_emitted_without_leaking_paths(client, caplog):
    headers, _ = register_and_login(client, "audit_doc@example.com", "Audit User")
    with caplog.at_level(logging.INFO):
        gen = client.post(
            "/api/v1/files/generate",
            headers=headers,
            json={"files": [{"filename": "audit_test.txt", "content": "Sensitive body content never logged"}]},
        )
        assert gen.status_code == 201
        fid = gen.json()["files"][0]["id"]
        client.get(f"/api/v1/files/{fid}/preview", headers=headers)
        client.get(f"/api/v1/files/{fid}/download", headers=headers)
        client.delete(f"/api/v1/files/{fid}", headers=headers)

    logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "AUDIT file_generated" in logs
    assert "AUDIT file_previewed" in logs
    assert "AUDIT file_downloaded" in logs
    assert "AUDIT file_deleted" in logs
    assert "Sensitive body content never logged" not in logs

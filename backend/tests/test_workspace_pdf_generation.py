"""Tests for context-aware PDF generation from existing/workspace/ZIP files."""

from __future__ import annotations

import io
import zipfile
from unittest.mock import AsyncMock, patch

import pytest
from pypdf import PdfReader

from app.agent.coding_loop import CodingAgentLoop
from app.agent.orchestrator import AscenAgent, _is_direct_artifact_export
from app.agent.workspace_tools import WorkspaceOverlay, WorkspaceToolExecutor
from app.core.exceptions import ConfigurationError, ValidationError
from app.database.models import CodeWorkspace, Conversation, FileRecord, Message, User
from app.integrations.base import ProviderChatResponse, ToolCall
from app.security.file_validation import resolve_user_storage_path
from app.services.file_generation_service import GeneratedFileSpec, file_generation_service
from app.services.file_reference_resolver import (
    format_files_as_pdf_markdown,
    generate_pdf_from_files,
    inspect_zip_safe,
    is_safe_readable_path,
    read_zip_entry_text,
    resolve_files_from_conversation_and_attachments,
    select_paths_for_pdf,
)
from app.services.workspace_service import workspace_service
from tests.conftest import register_and_login


def _make_zip_bytes(files: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data if isinstance(data, bytes) else data.encode("utf-8"))
    return buf.getvalue()


def _create_user_and_conv(db_session, email: str = "pdfuser@example.com") -> tuple[User, Conversation]:
    user = User(email=email, full_name="PDF Tester", password_hash="x", role="user")
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    conv = Conversation(user_id=user.id, title="PDF Test Chat")
    db_session.add(conv)
    db_session.commit()
    db_session.refresh(conv)
    return user, conv


def _create_workspace(db_session, user: User, conv: Conversation, name: str, files: dict[str, str]) -> CodeWorkspace:
    entries = [(rel, body.encode("utf-8")) for rel, body in files.items()]
    ws = workspace_service.ingest_folder_entries(
        db_session,
        user_id=user.id,
        entries=entries,
        name=name,
        conversation_id=conv.id,
    )
    return ws


def _read_pdf_text(user_id: str, record: FileRecord) -> tuple[int, str, bytes]:
    p = resolve_user_storage_path(user_id, record.stored_name)
    raw = p.read_bytes()
    assert raw.startswith(b"%PDF-")
    reader = PdfReader(io.BytesIO(raw))
    text = "\n".join((page.extract_text() or "") for page in reader.pages)
    return len(reader.pages), text, raw


# ---------------------------------------------------------------------------
# Unit tests: safe path validation, ZIP inspection & deterministic selection
# ---------------------------------------------------------------------------

def test_is_safe_readable_path_blocks_secrets_and_traversal():
    assert is_safe_readable_path("src/app.py") is True
    assert is_safe_readable_path("README.md") is True
    assert is_safe_readable_path("Main.java") is True
    assert is_safe_readable_path("web/utils.js") is True
    assert is_safe_readable_path(".env.example") is True

    assert is_safe_readable_path(".env") is False
    assert is_safe_readable_path(".env.local") is False
    assert is_safe_readable_path("config/secrets.json") is False
    assert is_safe_readable_path("keys/id_rsa") is False
    assert is_safe_readable_path("cert.pem") is False
    assert is_safe_readable_path("../escape.py") is False
    assert is_safe_readable_path("/etc/passwd") is False
    assert is_safe_readable_path("C:/Windows/win.ini") is False
    assert is_safe_readable_path("archive.zip") is False
    assert is_safe_readable_path("app.exe") is False


def test_inspect_zip_safe_filters_secrets_and_binaries():
    zbytes = _make_zip_bytes({
        "checker.py": "def is_prime(n):\n    return n > 1\n",
        "README.md": "# Prime Checker\nUsage docs.\n",
        "requirements.txt": "pytest>=8.0\n",
        ".env": "SECRET_KEY=supersecret\n",
        "blob.bin": b"\x00\x01\x02\x03",
    })
    entries = inspect_zip_safe(zbytes)
    paths = [e["path"] for e in entries]
    assert "checker.py" in paths
    assert "README.md" in paths
    assert "requirements.txt" in paths
    assert ".env" not in paths
    assert "blob.bin" not in paths

    with pytest.raises(ValidationError):
        read_zip_entry_text(zbytes, ".env")


def test_select_paths_from_zip_picks_sole_source_file_not_boilerplate():
    paths = ["number_check.py", "README.md", "requirements.txt"]
    status, selected, _ = select_paths_for_pdf("Generate a PDF for this file.", paths)
    assert status == "resolved"
    assert selected == ["number_check.py"]


def test_select_paths_explicit_filename_and_language_hints():
    paths = ["Main.java", "utils.js", "README.md", "requirements.txt"]

    st, sel, _ = select_paths_for_pdf("Generate a PDF for README.md", paths)
    assert st == "resolved" and sel == ["README.md"]

    st, sel, _ = select_paths_for_pdf("Export the JavaScript file as PDF", paths)
    assert st == "resolved" and sel == ["utils.js"]

    st, sel, _ = select_paths_for_pdf("Export the Java file to PDF", paths)
    assert st == "resolved" and sel == ["Main.java"]

    st, sel, _ = select_paths_for_pdf("Create a combined PDF of all source files", paths)
    assert st == "resolved" and set(sel) == {"Main.java", "utils.js"}


def test_select_paths_ambiguous_when_multiple_source_files():
    paths = ["alpha.py", "beta.py", "README.md"]
    st, cands, note = select_paths_for_pdf("Generate a PDF for this file.", paths)
    assert st == "ambiguous"
    assert set(cands) == {"alpha.py", "beta.py"}
    assert "Multiple" in note


def test_format_files_as_pdf_markdown_handles_backticks_and_multiple_files():
    title, sub, md = format_files_as_pdf_markdown([
        ("doc.py", "x = '```nested```'\n    indented = True\n")
    ])
    assert title == "doc.py"
    assert "````python" in md
    assert "    indented = True" in md

    title2, sub2, md2 = format_files_as_pdf_markdown([
        ("a.py", "print(1)\n"),
        ("README.md", "# Title\n\nDetails\n"),
    ])
    assert "a.py" in md2 and "README.md" in md2
    assert "2 file(s)" in sub2


# ---------------------------------------------------------------------------
# End-to-end PDF generation across languages & multi-page
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("rel_path,source_code,expected_tokens", [
    (
        "checker.py",
        "def is_even(n: int) -> bool:\n    return n % 2 == 0\n\nif __name__ == '__main__':\n    print(is_even(42))\n",
        ["def is_even", "return n % 2 == 0", "print(is_even(42))"],
    ),
    (
        "Main.java",
        "public class Main {\n    public static void main(String[] args) {\n        System.out.println(\"Ready\");\n    }\n}\n",
        ["public class Main", "public static void main", "System.out.println"],
    ),
    (
        "utils.js",
        "export function double(x) {\n  return x * 2;\n}\nconsole.log(double(21));\n",
        ["export function double", "return x * 2;", "console.log(double(21))"],
    ),
    (
        "README.md",
        "# Sample Service\n\n## Overview\n\nThis service validates input cleanly.\n",
        ["Sample Service", "Overview", "validates input"],
    ),
])
def test_generate_pdf_for_multiple_languages_and_docs(db_session, tmp_path, monkeypatch, rel_path, source_code, expected_tokens):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, conv = _create_user_and_conv(db_session)

    rec, art = generate_pdf_from_files(
        db_session,
        user_id=user.id,
        files_to_render=[(rel_path, source_code)],
        conversation_id=conv.id,
    )
    assert rec.mime_type == "application/pdf"
    assert rec.original_name.endswith(".pdf")
    assert art["type"] == "generated_file"
    assert art["download_url"] == f"/api/v1/files/{rec.id}/download"
    assert (rec.metadata_json or {}).get("source_files") == [rel_path]

    pages, extracted, _ = _read_pdf_text(user.id, rec)
    assert pages >= 1
    for tok in expected_tokens:
        assert tok in extracted, f"Missing {tok!r} in PDF text for {rel_path}"


def test_generate_multipage_pdf_preserves_all_sections(db_session, tmp_path, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, conv = _create_user_and_conv(db_session)

    long_py = "\n".join(f"def helper_{i}(value):\n    return value + {i}\n" for i in range(1, 85))
    rec, _ = generate_pdf_from_files(
        db_session,
        user_id=user.id,
        files_to_render=[("big_module.py", long_py)],
        conversation_id=conv.id,
    )
    pages, extracted, _ = _read_pdf_text(user.id, rec)
    assert pages >= 2
    assert "def helper_1(" in extracted
    assert "def helper_84(" in extracted


# ---------------------------------------------------------------------------
# Conversation ZIP resolution & PDF -> ZIP workflow
# ---------------------------------------------------------------------------

def test_resolve_from_previous_zip_selects_source_file_only(db_session, tmp_path, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, conv = _create_user_and_conv(db_session)

    spec = GeneratedFileSpec(
        filename="sample_project.zip",
        title="Sample Project",
        files=[
            {"path": "number_util.py", "content": "def square(n):\n    return n * n\n\nprint(square(9))\n"},
            {"path": "README.md", "content": "# Sample Project\nDo not include this in single-file PDF.\n"},
            {"path": "requirements.txt", "content": "pytest\n"},
        ],
        ensure_readme=False,
    )
    zip_rec, _ = file_generation_service.create_file(db_session, user_id=user.id, spec=spec, conversation_id=conv.id)

    db_session.add(Message(
        conversation_id=conv.id,
        role="assistant",
        content="Created sample_project.zip containing number_util.py, README.md, and requirements.txt.",
        status="completed",
    ))
    db_session.commit()

    res = resolve_files_from_conversation_and_attachments(
        db_session,
        user_id=user.id,
        conversation_id=conv.id,
        prompt="Generate a PDF for this file.",
    )
    assert res.status == "resolved"
    assert [p for p, _ in res.selected] == ["sample_project/number_util.py"]
    assert "sample_project.zip" in res.source_label

    pdf_rec, _ = generate_pdf_from_files(
        db_session,
        user_id=user.id,
        files_to_render=res.selected,
        subtitle=res.source_label,
        conversation_id=conv.id,
    )
    _, pdf_text, _ = _read_pdf_text(user.id, pdf_rec)
    assert "def square(n):" in pdf_text
    assert "Do not include this in single-file PDF." not in pdf_text

    # Now package conversation files (PDF + earlier ZIP) into a follow-up ZIP
    bundle_rec, bundle_art = file_generation_service.create_conversation_zip(
        db_session,
        user_id=user.id,
        conversation_id=conv.id,
        filename="followup_bundle.zip",
    )
    bundle_path = resolve_user_storage_path(user.id, bundle_rec.stored_name)
    with zipfile.ZipFile(bundle_path, "r") as zf:
        names = zf.namelist()
    assert pdf_rec.original_name in names
    assert zip_rec.original_name in names
    assert bundle_art["extension"] == ".zip"


def test_resolve_from_ambiguous_zip_returns_candidates_without_guessing(db_session, tmp_path, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, conv = _create_user_and_conv(db_session)

    spec = GeneratedFileSpec(
        filename="multi.zip",
        title="Multi Source",
        files=[
            {"path": "alpha.py", "content": "print('alpha')\n"},
            {"path": "beta.py", "content": "print('beta')\n"},
            {"path": "README.md", "content": "# Multi\n"},
        ],
        ensure_readme=False,
    )
    file_generation_service.create_file(db_session, user_id=user.id, spec=spec, conversation_id=conv.id)
    res = resolve_files_from_conversation_and_attachments(
        db_session,
        user_id=user.id,
        conversation_id=conv.id,
        prompt="Generate a PDF for this file.",
    )
    assert res.status == "ambiguous"
    assert set(res.candidates) == {"multi/alpha.py", "multi/beta.py"}


# ---------------------------------------------------------------------------
# WorkspaceToolExecutor & CodingAgentLoop tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_workspace_tool_executor_generate_pdf_and_zip(db_session, tmp_path, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, conv = _create_user_and_conv(db_session)
    ws = _create_workspace(db_session, user, conv, "demo-ws", {
        "worker.py": "def compute(x):\n    return x + 10\n",
        "README.md": "# Demo WS\n",
    })
    overlay = WorkspaceOverlay(base_files=workspace_service.read_all_files(ws))
    executor = WorkspaceToolExecutor(ws, overlay, user_id=user.id, db=db_session)

    pdf_res = await executor.execute("generate_pdf", {"paths": ["worker.py"]})
    assert pdf_res["ok"] is True
    assert pdf_res["filename"] == "worker.pdf"
    assert pdf_res["source_files"] == ["worker.py"]
    assert len(overlay.generated_artifacts) == 1

    rec = db_session.query(FileRecord).filter(FileRecord.id == pdf_res["file_id"]).first()
    assert rec is not None
    assert rec.metadata_json["workspace_id"] == ws.id

    # Secret / traversal paths must be rejected
    bad_res = await executor.execute("generate_pdf", {"paths": ["../secret.py"]})
    assert bad_res["ok"] is False

    # Follow-up ZIP generation works inside the same workspace
    zip_res = await executor.execute("generate_zip", {"output_filename": "demo_export.zip"})
    assert zip_res["ok"] is True
    assert zip_res["filename"] == "demo_export.zip"
    assert zip_res["file_count"] >= 2
    assert len(overlay.generated_artifacts) == 2


@pytest.mark.asyncio
async def test_coding_loop_persists_pdf_artifact_from_tool_call(db_session, tmp_path, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, conv = _create_user_and_conv(db_session)
    ws = _create_workspace(db_session, user, conv, "loop-ws", {
        "solver.py": "def solve(v):\n    return v * 3\n",
        "README.md": "# Solver\n",
    })

    turn_1 = ProviderChatResponse(
        content="",
        provider="mock",
        model_id="mock-code",
        tool_calls=[ToolCall(id="tc-1", name="generate_pdf", arguments={"paths": ["solver.py"]})],
    )
    turn_2 = ProviderChatResponse(
        content="Generated solver.pdf containing solver.py.",
        provider="mock",
        model_id="mock-code",
    )

    loop = CodingAgentLoop()
    with patch.object(loop.router, "route_with_tools", new=AsyncMock(side_effect=[turn_1, turn_2])):
        result = await loop.run(
            db_session,
            ws=ws,
            user_id=user.id,
            instruction="Generate a PDF for this file.",
        )

    assert result["status"] == "completed"
    assert len(result["artifacts"]) == 1
    art = result["artifacts"][0]
    assert art["type"] == "generated_file"
    assert art["filename"] == "solver.pdf"

    # Artifact persisted on workspace conversation history for reload persistence
    db_session.refresh(ws)
    last_msg = ws.conversation_history_json[-1]
    assert last_msg["role"] == "assistant"
    assert len(last_msg["artifacts"]) == 1
    assert last_msg["artifacts"][0]["file_id"] == art["file_id"]

    # No duplicate FileRecord created
    records = db_session.query(FileRecord).filter(FileRecord.user_id == user.id, FileRecord.mime_type == "application/pdf").all()
    assert len(records) == 1


@pytest.mark.asyncio
async def test_coding_loop_recovers_when_model_refuses_pdf_or_unconfigured(db_session, tmp_path, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, conv = _create_user_and_conv(db_session)
    ws = _create_workspace(db_session, user, conv, "fallback-ws", {
        "calc.py": "def add(a, b):\n    return a + b\n",
        "README.md": "# Calc\n",
    })

    # Case 1: Model wrongly claims it cannot create PDF files
    refusal = ProviderChatResponse(
        content="I'm sorry, I cannot create downloadable PDF files directly.",
        provider="mock",
        model_id="mock-code",
    )
    loop = CodingAgentLoop()
    with patch.object(loop.router, "route_with_tools", new=AsyncMock(return_value=refusal)):
        res1 = await loop.run(db_session, ws=ws, user_id=user.id, instruction="Generate a PDF for this file.")
    assert len(res1["artifacts"]) == 1
    assert res1["artifacts"][0]["filename"] == "calc.pdf"
    assert "cannot create" not in res1["message"].lower()

    # Case 2: No LLM provider configured at all
    with patch.object(loop.router, "route_with_tools", new=AsyncMock(side_effect=ConfigurationError("No provider configured"))):
        res2 = await loop.run(db_session, ws=ws, user_id=user.id, instruction="Export calc.py as PDF.")
    assert len(res2["artifacts"]) == 1
    assert res2["artifacts"][0]["filename"] == "calc.pdf"


# ---------------------------------------------------------------------------
# AscenAgent orchestrator tests with attached workspace & ZIP
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_orchestrator_pdf_export_with_attached_workspace_and_routing(db_session, tmp_path, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, conv = _create_user_and_conv(db_session)
    ws = _create_workspace(db_session, user, conv, "orch-ws", {
        "app.py": "def greet(name):\n    return f'Hello, {name}'\n",
        "Main.java": "public class Main {}\n",
        "README.md": "# Orch WS\n",
    })

    assert _is_direct_artifact_export("Generate a PDF for this file.") is True
    assert _is_direct_artifact_export("Convert Main.java to PDF") is True
    assert _is_direct_artifact_export("Add a PDF export endpoint to app.py") is False

    agent = AscenAgent()
    res = await agent.handle_user_request(
        db_session,
        user_id=user.id,
        conversation=conv,
        prompt="Convert Main.java to PDF",
        attached_files=[],
        workspace=ws,
    )
    assert res.status == "completed"
    assert len(res.artifacts) == 1
    assert res.artifacts[0]["filename"] == "Main.pdf"

    # Multi-file explicit request with .py and .md must still hit PDF resolver directly
    res_multi = await agent.handle_user_request(
        db_session,
        user_id=user.id,
        conversation=conv,
        prompt="Generate a PDF for app.py and README.md",
        attached_files=[],
        workspace=ws,
    )
    assert res_multi.status == "completed"
    assert len(res_multi.artifacts) == 1
    _, text, _ = _read_pdf_text(
        user.id,
        db_session.query(FileRecord).filter(FileRecord.id == res_multi.artifacts[0]["file_id"]).first(),
    )
    assert "def greet(name):" in text
    assert "Orch WS" in text


# ---------------------------------------------------------------------------
# Workspace ownership permission enforcement on files API
# ---------------------------------------------------------------------------

def test_workspace_file_download_and_metadata_verify_ownership(client, db_session):
    alice_headers, _ = register_and_login(client, "alice_pdf@example.com", "Alice")
    bob_headers, _ = register_and_login(client, "bob_pdf@example.com", "Bob")

    alice = db_session.query(User).filter(User.email == "alice_pdf@example.com").first()
    conv = Conversation(user_id=alice.id, title="Alice PDF")
    db_session.add(conv)
    db_session.commit()
    db_session.refresh(conv)
    ws = _create_workspace(db_session, alice, conv, "alice-ws", {"secret_algo.py": "print('hi')\n"})

    rec, _ = generate_pdf_from_files(
        db_session,
        user_id=alice.id,
        files_to_render=[("secret_algo.py", "print('hi')\n")],
        conversation_id=conv.id,
        workspace_id=ws.id,
    )

    # Alice can fetch metadata and download
    meta_ok = client.get(f"/api/v1/files/{rec.id}/metadata", headers=alice_headers)
    assert meta_ok.status_code == 200
    dl_ok = client.get(f"/api/v1/files/{rec.id}/download?download=1", headers=alice_headers)
    assert dl_ok.status_code == 200
    assert dl_ok.content.startswith(b"%PDF-")

    # Bob cannot access metadata, download, or delete Alice's workspace PDF
    assert client.get(f"/api/v1/files/{rec.id}/metadata", headers=bob_headers).status_code == 404
    assert client.get(f"/api/v1/files/{rec.id}/download?download=1", headers=bob_headers).status_code == 404
    assert client.delete(f"/api/v1/files/{rec.id}", headers=bob_headers).status_code == 404

    # Even if a record mistakenly pointed to another user's workspace, ownership check blocks it
    bob = db_session.query(User).filter(User.email == "bob_pdf@example.com").first()
    bob_conv = Conversation(user_id=bob.id, title="Bob Chat")
    db_session.add(bob_conv)
    db_session.commit()
    db_session.refresh(bob_conv)
    bad_rec, _ = generate_pdf_from_files(
        db_session,
        user_id=bob.id,
        files_to_render=[("x.py", "print(1)\n")],
        conversation_id=bob_conv.id,
        workspace_id=ws.id,  # Alice's workspace ID!
    )
    assert client.get(f"/api/v1/files/{bad_rec.id}/metadata", headers=bob_headers).status_code == 404
    assert client.get(f"/api/v1/files/{bad_rec.id}/download", headers=bob_headers).status_code == 404
    assert client.delete(f"/api/v1/files/{bad_rec.id}", headers=bob_headers).status_code == 404


# ---------------------------------------------------------------------------
# Terse / verbless PDF phrasing, code_execution resolution & tool registration
# ---------------------------------------------------------------------------

def test_terse_pdf_and_zip_intent_detection():
    from app.services.file_intent import detect_file_generation_request

    for prompt in [
        "pdf for this file",
        "give me pdf for this file",
        "get me a pdf of Main.java",
        "send me the pdf",
        "need a pdf for README.md",
        "this file as pdf",
        "main.js to pdf",
        "pdf please",
        "Create a PDF for this file",
    ]:
        intent = detect_file_generation_request(prompt)
        assert intent is not None, f"Expected intent for {prompt!r}"
        assert ".pdf" in intent.formats, f"Expected .pdf for {prompt!r}, got {intent.formats}"

    for prompt in ["give me zip for this file", "zip for this project", "this project as zip"]:
        intent = detect_file_generation_request(prompt)
        assert intent is not None, f"Expected ZIP intent for {prompt!r}"
        assert ".zip" in intent.formats

    for neg in [
        "what is a pdf",
        "how do I generate a pdf in python",
        "explain pdf format",
        "compare pdf and docx",
        "this pdf mentions revenue",
    ]:
        assert detect_file_generation_request(neg) is None, f"Should NOT trigger file gen for {neg!r}"


def test_coding_loop_tool_definitions_include_pdf_and_zip():
    from app.agent.workspace_tools import WORKSPACE_TOOL_DEFINITIONS

    by_name = {t.name: t for t in WORKSPACE_TOOL_DEFINITIONS}
    assert "generate_pdf" in by_name
    assert "generate_zip" in by_name

    pdf_schema = by_name["generate_pdf"].parameters
    assert pdf_schema["type"] == "object"
    assert "paths" in pdf_schema["properties"]
    assert "output_filename" in pdf_schema["properties"]
    assert "paths" in pdf_schema["required"]

    zip_schema = by_name["generate_zip"].parameters
    assert zip_schema["type"] == "object"
    assert "paths" in zip_schema["properties"]


@pytest.mark.asyncio
async def test_terse_pdf_after_code_execution_and_after_zip(db_session, tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, conv = _create_user_and_conv(db_session)

    t0 = datetime.now(timezone.utc) - timedelta(minutes=5)
    # Step 1: User generated Python code (code_execution artifact, NO ZIP yet!)
    db_session.add(Message(
        conversation_id=conv.id,
        role="assistant",
        content="Executed Python in isolated Docker sandbox.",
        status="completed",
        created_at=t0,
        artifacts=[{
            "type": "code_execution",
            "language": "python",
            "entry_file": "main.py",
            "files": [{"name": "main.py", "content": "def is_prime(n):\n    return n > 1 and all(n % i for i in range(2, n))\n"}],
        }],
    ))
    db_session.commit()

    # Step 2: "give me pdf for this file" -> resolves code_execution main.py cleanly!
    agent = AscenAgent()
    res1 = await agent.handle_user_request(
        db_session,
        user_id=user.id,
        conversation=conv,
        prompt="give me pdf for this file",
        attached_files=[],
    )
    assert res1.status == "completed"
    assert len(res1.artifacts) == 1
    assert res1.artifacts[0]["filename"] == "main.pdf"
    rec1 = db_session.query(FileRecord).filter(FileRecord.id == res1.artifacts[0]["file_id"]).first()
    _, txt1, _ = _read_pdf_text(user.id, rec1)
    assert "def is_prime(n):" in txt1

    # Step 3: Newer ZIP archive containing checker.py, README.md, requirements.txt
    spec = GeneratedFileSpec(
        filename="checker_bundle.zip",
        title="Checker Bundle",
        files=[
            {"path": "checker.py", "content": "def check(x):\n    return str(x) == str(x)[::-1]\n"},
            {"path": "README.md", "content": "# Checker Bundle\n"},
            {"path": "requirements.txt", "content": "# none\n"},
        ],
        ensure_readme=False,
    )
    zrec, _ = file_generation_service.create_file(db_session, user_id=user.id, spec=spec, conversation_id=conv.id)
    zrec.created_at = t0 + timedelta(minutes=2)
    db_session.commit()

    # Step 4: Exact user prompt "pdf for this file" -> picks checker_bundle/checker.py from newer ZIP!
    res2 = await agent.handle_user_request(
        db_session,
        user_id=user.id,
        conversation=conv,
        prompt="pdf for this file",
        attached_files=[],
    )
    assert res2.status == "completed"
    assert len(res2.artifacts) == 1
    assert res2.artifacts[0]["filename"] == "checker.pdf"
    rec2 = db_session.query(FileRecord).filter(FileRecord.id == res2.artifacts[0]["file_id"]).first()
    _, txt2, _ = _read_pdf_text(user.id, rec2)
    assert "def check(x):" in txt2
    assert "Checker Bundle" not in txt2


@pytest.mark.asyncio
async def test_coding_loop_recovers_from_file_system_refusal_for_terse_pdf(db_session, tmp_path, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, conv = _create_user_and_conv(db_session)
    ws = _create_workspace(db_session, user, conv, "terse-ws", {
        "check.py": "def verify(s):\n    return s == s[::-1]\n",
        "README.md": "# Check\n",
    })

    exact_refusal = ProviderChatResponse(
        content="As an AI, I do not have a file system to generate and host downloadable `.pdf` files.",
        provider="mock",
        model_id="mock-code",
    )
    loop = CodingAgentLoop()
    with patch.object(loop.router, "route_with_tools", new=AsyncMock(return_value=exact_refusal)):
        res = await loop.run(db_session, ws=ws, user_id=user.id, instruction="pdf for this file")

    assert len(res["artifacts"]) == 1
    assert res["artifacts"][0]["filename"] == "check.pdf"
    assert "do not have a file system" not in res["message"].lower()


@pytest.mark.asyncio
async def test_readme_history_never_hijacks_code_file_or_this_file_pdf(db_session, tmp_path, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, conv = _create_user_and_conv(db_session)

    spec = GeneratedFileSpec(
        filename="checker_app.zip",
        title="Checker App",
        files=[
            {"path": "README.md", "content": "# Checker App\nDocumentation only.\n"},
            {"path": "main.py", "content": "def is_valid(n):\n    return str(n) == str(n)[::-1]\n"},
            {"path": "requirements.txt", "content": "# none\n"},
        ],
        ensure_readme=False,
    )
    file_generation_service.create_file(db_session, user_id=user.id, spec=spec, conversation_id=conv.id)

    # Simulate repeated previous assistant replies mentioning README.md (including old PDF exports)
    for _ in range(3):
        db_session.add(Message(
            conversation_id=conv.id,
            role="assistant",
            content="I generated README.pdf from checker_app/README.md.",
            status="completed",
            artifacts=[{"type": "generated_file", "filename": "README.pdf", "extension": ".pdf"}],
        ))
    db_session.commit()

    agent = AscenAgent()
    for prompt in ("pdf for this file", "generate pdf of code file"):
        res = await agent.handle_user_request(
            db_session,
            user_id=user.id,
            conversation=conv,
            prompt=prompt,
            attached_files=[],
        )
        assert res.status == "completed"
        assert len(res.artifacts) == 1
        assert res.artifacts[0]["filename"] == "main.pdf", f"{prompt!r} picked {res.artifacts[0]['filename']!r}"
        rec = db_session.query(FileRecord).filter(FileRecord.id == res.artifacts[0]["file_id"]).first()
        _, txt, _ = _read_pdf_text(user.id, rec)
        assert "def is_valid(n):" in txt
        assert "Documentation only." not in txt

    # Explicit README request still picks README.md cleanly
    res_readme = await agent.handle_user_request(
        db_session,
        user_id=user.id,
        conversation=conv,
        prompt="generate pdf for README.md",
        attached_files=[],
    )
    assert res_readme.artifacts[0]["filename"] == "README.pdf"


@pytest.mark.asyncio
async def test_acceptance_suite_source_selection_and_exclusions(db_session, tmp_path, monkeypatch):
    """Covers all 5 acceptance prompts, config/doc exclusions, and main entry priority."""
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, conv = _create_user_and_conv(db_session)

    # Include README.md FIRST alphabetically, plus configs/manifests/lock files and palindrome.py
    spec = GeneratedFileSpec(
        filename="palindrome_checker.zip",
        title="Palindrome Checker",
        files=[
            {"path": "README.md", "content": "# Palindrome Checker\nDocs only — never auto-selected for code PDF.\n"},
            {"path": "package.json", "content": '{"name": "palindrome-checker"}\n'},
            {"path": "package-lock.json", "content": '{"lockfileVersion": 3}\n'},
            {"path": "tsconfig.json", "content": '{"compilerOptions": {}}\n'},
            {"path": "vite.config.js", "content": "export default {};\n"},
            {"path": "requirements.txt", "content": "# no deps\n"},
            {"path": "palindrome.py", "content": "def is_palindrome(n: int) -> bool:\n    s = str(n)\n    return s == s[::-1]\n\nif __name__ == '__main__':\n    print(is_palindrome(121))\n"},
        ],
        ensure_readme=False,
    )
    file_generation_service.create_file(db_session, user_id=user.id, spec=spec, conversation_id=conv.id)

    # Seed a stale previous README.pdf to confirm it is never reused for code PDF requests
    db_session.add(Message(
        conversation_id=conv.id,
        role="assistant",
        content="I generated README.pdf from palindrome_checker/README.md.",
        status="completed",
        artifacts=[{"type": "generated_file", "filename": "README.pdf", "extension": ".pdf"}],
    ))
    db_session.commit()

    agent = AscenAgent()
    ws = _create_workspace(db_session, user, conv, "pal-ws", {
        "README.md": "# Palindrome Checker\nDocs only.\n",
        "package.json": '{"name": "pal"}\n',
        "requirements.txt": "# none\n",
        "vite.config.ts": "export default {};\n",
        "palindrome.py": "def is_palindrome(n: int) -> bool:\n    s = str(n)\n    return s == s[::-1]\n",
    })
    loop = CodingAgentLoop()

    expected_cases = [
        ("Generate PDF of code file", "palindrome.pdf", "def is_palindrome"),
        ("Create PDF of palindrome.py", "palindrome.pdf", "def is_palindrome"),
        ("Make PDF for this Python program", "palindrome.pdf", "def is_palindrome"),
        ("Generate PDF from the previous ZIP", "palindrome.pdf", "def is_palindrome"),
        ("Create PDF of README", "README.pdf", "Palindrome Checker"),
    ]

    for prompt, expected_pdf, expected_snippet in expected_cases:
        res = await agent.handle_user_request(
            db_session,
            user_id=user.id,
            conversation=conv,
            prompt=prompt,
            attached_files=[],
        )
        assert res.status == "completed", f"Failed for {prompt!r}"
        assert len(res.artifacts) == 1, f"No artifact for {prompt!r}: {res.content}"
        art = res.artifacts[0]
        assert art["filename"] == expected_pdf, f"{prompt!r} produced {art['filename']!r}, expected {expected_pdf!r}"
        rec = db_session.query(FileRecord).filter(FileRecord.id == art["file_id"]).first()
        _, pdf_text, _ = _read_pdf_text(user.id, rec)
        assert expected_snippet in pdf_text, f"{prompt!r} PDF missing {expected_snippet!r}"
        assert (rec.metadata_json or {}).get("selection_reason"), f"{prompt!r} missing selection_reason"

    # Also verify CodingAgentLoop deterministically picks palindrome.py even when README.md is active!
    ws_res = await loop.run(
        db_session,
        ws=ws,
        user_id=user.id,
        instruction="Generate PDF of code file",
        active_file="README.md",
    )
    assert ws_res["status"] == "completed"
    assert len(ws_res["artifacts"]) == 1
    assert ws_res["artifacts"][0]["filename"] == "palindrome.pdf"
    assert "Reason:" in ws_res["message"]
    ws_rec = db_session.query(FileRecord).filter(FileRecord.id == ws_res["artifacts"][0]["file_id"]).first()
    _, ws_pdf_text, _ = _read_pdf_text(user.id, ws_rec)
    assert "def is_palindrome" in ws_pdf_text
    assert "Docs only." not in ws_pdf_text

    # Verify main entry source file priority when helper file also exists
    st, sel, reason = select_paths_for_pdf(
        "Generate PDF of code file",
        ["README.md", "package.json", "vite.config.js", "utils.py", "main.py"],
    )
    assert st == "resolved"
    assert sel == ["main.py"]
    assert "main" in reason.lower()

    # Multi-language check (Java, TypeScript, Go, Rust, C#, C++, PHP)
    for fname in ["Main.java", "app.ts", "main.go", "main.rs", "Program.cs", "main.cpp", "index.php"]:
        st_l, sel_l, _ = select_paths_for_pdf("Generate PDF of code file", ["README.md", "package.json", fname])
        assert st_l == "resolved" and sel_l == [fname], f"Failed for {fname}"


@pytest.mark.asyncio
async def test_authored_pdf_report_not_hijacked_by_previous_code_or_readme(db_session, tmp_path, monkeypatch):
    """Authored topical/compound PDF prompts must invoke the LLM, never dump stale main.py/README.md/script.sh."""
    import json
    from datetime import datetime, timedelta, timezone
    from app.core.config import get_settings
    from app.services.file_intent import _extract_json_object
    from app.services.file_reference_resolver import should_resolve_existing_file_for_pdf

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, conv = _create_user_and_conv(db_session, email="authored_pdf@example.com")
    t0 = datetime.now(timezone.utc) - timedelta(minutes=10)

    # Seed conversation with prior Python code_execution, README markdown block, script.sh block,
    # and a latest plain-text API answer (mirroring real conversation history).
    db_session.add(Message(
        conversation_id=conv.id,
        role="assistant",
        content="```bash\necho old script\n```",
        status="completed",
        created_at=t0,
    ))
    db_session.add(Message(
        conversation_id=conv.id,
        role="assistant",
        content="```python\nimport sqlite3\nprint('old db script')\n```",
        status="completed",
        created_at=t0 + timedelta(minutes=1),
        artifacts=[{
            "type": "code_execution",
            "language": "python",
            "entry_file": "main.py",
            "files": [{"name": "main.py", "content": "import sqlite3\nprint('old db script')\n"}],
        }],
    ))
    db_session.add(Message(
        conversation_id=conv.id,
        role="assistant",
        content="```markdown\n# Old Readme\nUnrelated.\n```",
        status="completed",
        created_at=t0 + timedelta(minutes=2),
    ))
    db_session.add(Message(
        conversation_id=conv.id,
        role="assistant",
        content="An API is a set of rules allowing software applications to communicate.",
        status="completed",
        created_at=t0 + timedelta(minutes=3),
    ))
    db_session.commit()

    authored_prompts = [
        "Create a detailed PDF report explaining Artificial Intelligence, Machine Learning, Deep Learning, and Generative AI. Include headings, examples, comparison tables, and a conclusion. Provide a downloadable PDF.",
        "Explain machine learning using headings, bullet points, a numbered example, and a short conclusion. and make pdf for this",
        "Generate a PDF about Python decorators with examples and a comparison table",
        "Write a PDF guide on Python file handling",
        "make pdf for this",
    ]
    for prompt in authored_prompts:
        assert should_resolve_existing_file_for_pdf(
            prompt, db=db_session, user_id=user.id, conversation_id=conv.id
        ) is False, f"Should NOT resolve existing file for {prompt!r}"

    # Explicit existing-file prompts must STILL resolve existing files
    existing_file_prompts = [
        "Generate a PDF for this file.",
        "pdf for this file",
        "Generate PDF of code file",
        "Create PDF of palindrome.py",
        "Make PDF for this Python program",
        "Generate PDF from the previous ZIP",
        "Create PDF of README",
        "Export the JavaScript file as PDF",
    ]
    for prompt in existing_file_prompts:
        assert should_resolve_existing_file_for_pdf(
            prompt, db=db_session, user_id=user.id, conversation_id=conv.id
        ) is True, f"SHOULD resolve existing file for {prompt!r}"

    # Verify AscenAgent invokes LLM and produces the requested AI/ML report PDF (NOT main.pdf!)
    llm_payload = json.dumps({
        "summary": "Generated AI_ML_DL_GenAI_Report.pdf covering AI, ML, DL, and Generative AI.",
        "files": [{
            "filename": "AI_ML_DL_GenAI_Report.pdf",
            "title": "AI, ML, Deep Learning & Generative AI",
            "subtitle": "Comprehensive Technical Report",
            "content": (
                "## Artificial Intelligence\n\nBroad field of intelligent systems.\n\n"
                "| Field | Focus |\n| --- | --- |\n| AI | General reasoning |\n| ML | Learning from data |\n\n"
                "## Conclusion\n\nEach subfield builds upon the last."
            ),
        }],
    })
    agent = AscenAgent()
    route_mock = AsyncMock(return_value=ProviderChatResponse(
        content=llm_payload, provider="mock", model_id="mock-reason"
    ))
    with patch.object(agent.router, "route_chat", new=route_mock):
        res = await agent.handle_user_request(
            db_session,
            user_id=user.id,
            conversation=conv,
            prompt=authored_prompts[0],
            attached_files=[],
        )

    assert route_mock.await_count == 1
    assert res.status == "completed"
    assert len(res.artifacts) == 1
    assert res.artifacts[0]["filename"] == "AI_ML_DL_GenAI_Report.pdf"
    rec = db_session.query(FileRecord).filter(FileRecord.id == res.artifacts[0]["file_id"]).first()
    _, pdf_text, _ = _read_pdf_text(user.id, rec)
    assert "Artificial Intelligence" in pdf_text
    assert "Conclusion" in pdf_text
    assert "old db script" not in pdf_text

    # Verify _extract_json_object tolerates raw unescaped newlines in LLM JSON strings
    raw_with_newlines = '{\n  "summary": "ok",\n  "files": [{"filename": "a.pdf", "content": "# Title\n\nBody"}]\n}'
    parsed = _extract_json_object(raw_with_newlines)
    assert parsed is not None
    assert parsed["files"][0]["filename"] == "a.pdf"


@pytest.mark.asyncio
async def test_terse_make_pdf_after_code_execution_still_resolves_code(db_session, tmp_path, monkeypatch):
    """When the most recent turn IS a code_execution artifact, 'make pdf for this' resolves it."""
    from app.core.config import get_settings
    from app.services.file_reference_resolver import should_resolve_existing_file_for_pdf

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, conv = _create_user_and_conv(db_session, email="deictic_code@example.com")
    db_session.add(Message(
        conversation_id=conv.id,
        role="assistant",
        content="Executed Python script.",
        status="completed",
        artifacts=[{
            "type": "code_execution",
            "language": "python",
            "entry_file": "calc.py",
            "files": [{"name": "calc.py", "content": "def mul(a, b):\n    return a * b\n"}],
        }],
    ))
    db_session.commit()

    assert should_resolve_existing_file_for_pdf(
        "make pdf for this", db=db_session, user_id=user.id, conversation_id=conv.id
    ) is True


@pytest.mark.asyncio
async def test_coding_loop_authored_pdf_does_not_dump_random_workspace_file(db_session, tmp_path, monkeypatch):
    """Inside a Code Workspace, an authored topical PDF report must NOT hijack to generate_pdf on app.py."""
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, conv = _create_user_and_conv(db_session, email="ws_authored_pdf@example.com")
    ws = _create_workspace(db_session, user, conv, "authored-ws", {
        "app.py": "print('unrelated workspace code')\n",
        "README.md": "# Unrelated\n",
    })

    turn_1 = ProviderChatResponse(
        content="",
        provider="mock",
        model_id="mock-code",
        tool_calls=[ToolCall(
            id="tc-doc",
            name="generate_document",
            arguments={
                "filename": "AI_Overview.pdf",
                "title": "AI Overview",
                "content": "## Artificial Intelligence\n\nOverview content.\n\n## Conclusion\n\nSummary.",
            },
        )],
    )
    turn_2 = ProviderChatResponse(
        content="Generated AI_Overview.pdf covering Artificial Intelligence.",
        provider="mock",
        model_id="mock-code",
    )

    loop = CodingAgentLoop()
    with patch.object(loop.router, "route_with_tools", new=AsyncMock(side_effect=[turn_1, turn_2])):
        res = await loop.run(
            db_session,
            ws=ws,
            user_id=user.id,
            instruction="Create a detailed PDF report explaining Artificial Intelligence with headings and a conclusion.",
            active_file="app.py",
        )

    assert res["status"] == "completed"
    assert len(res["artifacts"]) == 1
    assert res["artifacts"][0]["filename"] == "AI_Overview.pdf"
    rec = db_session.query(FileRecord).filter(FileRecord.id == res["artifacts"][0]["file_id"]).first()
    _, pdf_text, _ = _read_pdf_text(user.id, rec)
    assert "Artificial Intelligence" in pdf_text
    assert "unrelated workspace code" not in pdf_text




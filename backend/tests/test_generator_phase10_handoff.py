"""Generator Phase 10 tests: Safe generated-project handoff into Code Workspace."""

import io
import zipfile
from pathlib import Path

from app.core.config import get_settings
from app.database.models import CodeWorkspace, FileRecord, User
from app.security.auth import create_access_token, hash_password
from app.security.file_validation import save_user_file


def _make_user_and_headers(db_session, email: str, name: str = "Phase 10 User"):
    user = User(email=email, full_name=name, password_hash=hash_password("StrongPass!123"))
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    token = create_access_token(user.id)
    return user, {"Authorization": f"Bearer {token}"}


def _build_zip(entries: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, content in entries.items():
            zf.writestr(path, content.encode("utf-8"))
    return buf.getvalue()


def _save_zip_record(db_session, user_id: str, zip_bytes: bytes, filename: str = "shop-app.zip", mime: str = "application/zip") -> FileRecord:
    stored = save_user_file(user_id, ".zip", zip_bytes)
    rec = FileRecord(
        user_id=user_id,
        original_name=filename,
        stored_name=stored,
        mime_type=mime,
        size_bytes=len(zip_bytes),
        category="generated",
    )
    db_session.add(rec)
    db_session.commit()
    db_session.refresh(rec)
    return rec


def test_open_generated_project_preserves_structure_and_deduplicates_repeats(
    client, db_session, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, headers = _make_user_and_headers(db_session, "p10-owner@example.com")

    # Pre-existing workspace must remain untouched
    existing_ws = CodeWorkspace(
        user_id=user.id,
        name="existing-project",
        description="Do not overwrite",
        file_manifest_json=[],
        excluded_files_json=[],
        conversation_history_json=[],
    )
    db_session.add(existing_ws)
    db_session.commit()

    zip_bytes = _build_zip({
        "shop-app/backend/requirements.txt": "fastapi\nuvicorn\n",
        "shop-app/backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        "shop-app/frontend/package.json": '{"name":"fe","dependencies":{"react":"18"}}\n',
        "shop-app/frontend/src/App.jsx": "export default function App() { return <div />; }\n",
        "shop-app/README.md": "# Shop App\n",
    })
    rec = _save_zip_record(db_session, user.id, zip_bytes, filename="shop-app.zip")

    res = client.post(f"/api/v1/workspaces/from-file/{rec.id}?name=shop-app", headers=headers)
    assert res.status_code == 201, res.text
    ws_data = res.json()
    ws_id = ws_data["id"]
    assert ws_data["name"] == "shop-app"
    paths = sorted(f["path"] for f in ws_data["files"])
    assert paths == [
        "README.md",
        "backend/app/main.py",
        "backend/requirements.txt",
        "frontend/package.json",
        "frontend/src/App.jsx",
    ]

    # File contents preserved identically
    f_res = client.get(f"/api/v1/workspaces/{ws_id}/file?path=backend/app/main.py", headers=headers)
    assert f_res.status_code == 200
    assert "app = FastAPI()" in f_res.json()["content"]

    # Repeated click / duplicate request returns the SAME workspace (no duplicate created)
    res2 = client.post(f"/api/v1/workspaces/from-file/{rec.id}?name=shop-app", headers=headers)
    assert res2.status_code == 201
    assert res2.json()["id"] == ws_id

    all_ws = db_session.query(CodeWorkspace).filter(CodeWorkspace.user_id == user.id).all()
    assert len(all_ws) == 2  # existing-project + shop-app only
    assert any(w.id == existing_ws.id and w.name == "existing-project" for w in all_ws)


def test_rejects_invalid_and_unsafe_traversal_or_secret_only_zips(
    client, db_session, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user, headers = _make_user_and_headers(db_session, "p10-sec@example.com")

    # 1. Corrupt non-ZIP bytes
    bad_rec = _save_zip_record(db_session, user.id, b"not a zip archive", filename="broken.zip")
    r_bad = client.post(f"/api/v1/workspaces/from-file/{bad_rec.id}", headers=headers)
    assert r_bad.status_code == 400

    # 2. Wrong mime/extension
    txt_rec = FileRecord(
        user_id=user.id,
        original_name="notes.txt",
        stored_name=save_user_file(user.id, ".txt", b"hello"),
        mime_type="text/plain",
        size_bytes=5,
        category="generated",
    )
    db_session.add(txt_rec)
    db_session.commit()
    r_txt = client.post(f"/api/v1/workspaces/from-file/{txt_rec.id}", headers=headers)
    assert r_txt.status_code == 400

    # 3. ZIP containing ONLY path traversal + .env secret -> rejected cleanly, zero workspaces created
    evil_zip = _build_zip({
        "../outside.py": "print('escape')\n",
        ".env": "SECRET_KEY=topsecret\n",
    })
    evil_rec = _save_zip_record(db_session, user.id, evil_zip, filename="evil.zip")
    r_evil = client.post(f"/api/v1/workspaces/from-file/{evil_rec.id}", headers=headers)
    assert r_evil.status_code == 400
    assert db_session.query(CodeWorkspace).filter(CodeWorkspace.user_id == user.id).count() == 0

    # 4. Mixed ZIP imports only safe files and excludes traversal & .env secrets
    mixed_zip = _build_zip({
        "proj/app.py": "print('safe')\n",
        "proj/../escape.py": "print('bad')\n",
        "proj/.env": "API_KEY=should-never-import\n",
    })
    mixed_rec = _save_zip_record(db_session, user.id, mixed_zip, filename="mixed.zip")
    r_mix = client.post(f"/api/v1/workspaces/from-file/{mixed_rec.id}", headers=headers)
    assert r_mix.status_code == 201
    mix_paths = [f["path"] for f in r_mix.json()["files"]]
    assert mix_paths == ["app.py"]
    assert all(".env" not in p and "escape" not in p for p in mix_paths)


def test_cross_user_ownership_and_missing_file_rejected(
    client, db_session, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    owner, _owner_headers = _make_user_and_headers(db_session, "p10-a@example.com")
    other, other_headers = _make_user_and_headers(db_session, "p10-b@example.com")

    zip_bytes = _build_zip({"proj/main.py": "print(1)\n"})
    rec = _save_zip_record(db_session, owner.id, zip_bytes, filename="owner.zip")

    # Other user cannot ingest owner's generated ZIP
    r_cross = client.post(f"/api/v1/workspaces/from-file/{rec.id}", headers=other_headers)
    assert r_cross.status_code == 404
    assert db_session.query(CodeWorkspace).filter(CodeWorkspace.user_id == other.id).count() == 0

    # Missing file_id returns 404
    r_missing = client.post("/api/v1/workspaces/from-file/does-not-exist", headers=other_headers)
    assert r_missing.status_code == 404

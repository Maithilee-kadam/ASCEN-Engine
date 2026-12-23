import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from app.agent.orchestrator import AscenAgent
from app.core.exceptions import ValidationError
from app.database.models import Conversation, FileRecord, User
from app.integrations.base import ProviderChatResponse
from app.security.file_validation import validate_video_upload
from app.services.video_service import VideoUnderstandingService
from tests.conftest import register_and_login

# Minimal valid ISO-BMFF (MP4) header bytes
_VALID_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64
# Minimal valid EBML (WebM/MKV) header bytes
_VALID_WEBM = b"\x1a\x45\xdf\xa3\x01\x00\x00\x00\x00\x00\x00\x1f" + b"\x00" * 64


def test_validate_video_upload_accepts_and_rejects():
    name, ext, mime = validate_video_upload("demo.mp4", "video/mp4", _VALID_MP4)
    assert name == "demo.mp4" and ext == ".mp4" and mime == "video/mp4"

    name2, ext2, mime2 = validate_video_upload("clip.webm", "video/webm", _VALID_WEBM)
    assert name2 == "clip.webm" and ext2 == ".webm" and mime2 == "video/webm"

    with pytest.raises(ValidationError):
        validate_video_upload("empty.mp4", "video/mp4", b"")

    with pytest.raises(ValidationError):
        validate_video_upload("script.exe", "application/octet-stream", _VALID_MP4)

    with pytest.raises(ValidationError):
        validate_video_upload("fake.mp4", "video/mp4", b"NOT_A_REAL_VIDEO_HEADER_BYTES")

    with pytest.raises(ValidationError):
        validate_video_upload("fake.webm", "video/webm", _VALID_MP4)

    # Oversized rejection
    from app.core.config import get_settings
    cfg = get_settings()
    with patch.object(cfg, "MAX_VIDEO_UPLOAD_SIZE_MB", 0):
        with pytest.raises(ValidationError):
            validate_video_upload("big.mp4", "video/mp4", _VALID_MP4)


def test_multimodal_capabilities_and_video_upload_honest_unavailable(client):
    alice_headers, _ = register_and_login(client, "vid_alice@example.com", "Alice")
    bob_headers, _ = register_and_login(client, "vid_bob@example.com", "Bob")

    caps = client.get("/api/v1/multimodal/capabilities", headers=alice_headers)
    assert caps.status_code == 200, caps.text
    c_body = caps.json()
    assert c_body["image_generation"] is True
    assert c_body["speech_to_text"] is True
    assert c_body["text_to_speech"] is True
    assert "video_tools" in c_body

    up = client.post(
        "/api/v1/multimodal/video/upload",
        files={"file": ("demo.mp4", _VALID_MP4, "video/mp4")},
        headers=alice_headers,
    )
    assert up.status_code == 201, up.text
    file_id = up.json()["file_id"]
    assert file_id

    # Cross-user isolation: Bob cannot summarize or ask about Alice's video
    assert client.post(f"/api/v1/multimodal/video/{file_id}/summarize", headers=bob_headers).status_code == 404
    assert client.post(
        f"/api/v1/multimodal/video/{file_id}/ask",
        json={"question": "What happens in this video?"},
        headers=bob_headers,
    ).status_code == 404

    # When ffmpeg/ffprobe are unavailable, report honestly without fabricating summaries
    with patch(
        "app.services.video_service.detect_video_tools",
        return_value={"available": False, "ffmpeg": False, "ffprobe": False, "reason": "ffmpeg missing"},
    ):
        sum_resp = client.post(f"/api/v1/multimodal/video/{file_id}/summarize", headers=alice_headers)
    assert sum_resp.status_code == 200, sum_resp.text
    s_body = sum_resp.json()
    assert s_body["success"] is False
    assert s_body["data"]["status"] == "media_tools_unavailable"
    assert "ffmpeg" in (s_body["result_text"] or "").lower()


def test_video_service_mocked_ffmpeg_metadata_frames_audio_summary_and_qa(client, db_session):
    headers, _ = register_and_login(client, "vid_mock@example.com", "Vid Mock")
    up = client.post(
        "/api/v1/multimodal/video/upload",
        files={"file": ("lecture.mp4", _VALID_MP4, "video/mp4")},
        headers=headers,
    )
    assert up.status_code == 201, up.text
    file_id = up.json()["file_id"]
    user = db_session.query(User).filter(User.email == "vid_mock@example.com").first()

    class FakeRouter:
        async def route_chat(self, *, db, messages, capability, user_id, **kwargs):
            if capability == "vision":
                return ProviderChatResponse(content="A presenter stands beside a whiteboard.", provider="gemini", model_id="mock", tokens_in=5, tokens_out=8)
            return ProviderChatResponse(content="[00:05] Presenter introduces the system architecture.", provider="gemini", model_id="mock", tokens_in=10, tokens_out=12)

    class FakeSpeech:
        async def speech_to_text(self, **kwargs):
            return "Welcome to our architecture walkthrough."

    def _fake_which(name: str):
        return f"/usr/bin/{name}" if name in ("ffmpeg", "ffprobe") else None

    def _fake_run(cmd, **kwargs):
        m = MagicMock()
        m.returncode = 0
        if "ffprobe" in cmd[0]:
            m.stdout = json.dumps({
                "format": {"duration": "20.0", "format_name": "mp4"},
                "streams": [
                    {"codec_type": "video", "width": 1280, "height": 720, "codec_name": "h264"},
                    {"codec_type": "audio", "codec_name": "aac"},
                ],
            })
        else:
            out_path = Path(cmd[-1])
            if out_path.suffix == ".jpg":
                out_path.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)
            elif out_path.suffix == ".mp3":
                out_path.write_bytes(b"ID3" + b"\x00" * 400)
        return m

    svc = VideoUnderstandingService(router=FakeRouter(), speech=FakeSpeech())
    with patch("app.services.video_service.shutil.which", side_effect=_fake_which), patch(
        "app.services.video_service.subprocess.run", side_effect=_fake_run
    ):
        res = asyncio.run(svc.summarize_video(db_session, user_id=user.id, file_id=file_id, max_frames=3))
        assert res["success"] is True
        assert res["status"] == "completed"
        assert res["frames_analyzed"] == 3
        assert res["transcript"] == "Welcome to our architecture walkthrough."
        assert len(res["timestamps"]) == 3
        assert "00:05" in res["result_text"]

        qa = asyncio.run(
            svc.ask_video_question(db_session, user_id=user.id, file_id=file_id, question="What is shown on screen?", max_frames=2)
        )
        assert qa["success"] is True
        assert qa["frames_analyzed"] == 2


def test_unified_orchestrator_routes_video_and_audio(client, db_session):
    headers, _ = register_and_login(client, "orch_mm@example.com", "Orch MM")
    user = db_session.query(User).filter(User.email == "orch_mm@example.com").first()
    conv = Conversation(user_id=user.id, title="MM Test")
    db_session.add(conv)
    db_session.commit()
    db_session.refresh(conv)

    # Upload video file
    up = client.post(
        "/api/v1/multimodal/video/upload",
        files={"file": ("clip.mp4", _VALID_MP4, "video/mp4")},
        headers=headers,
    )
    vid_rec = db_session.query(FileRecord).filter(FileRecord.id == up.json()["file_id"]).first()

    agent = AscenAgent()
    from app.services import video_service as vs_mod
    from app.services import speech_service as ss_mod
    with patch.object(
        vs_mod.video_service,
        "summarize_video",
        AsyncMock(return_value={
            "success": True,
            "status": "completed",
            "result_text": "[00:02] Summary result.",
            "timestamps": ["00:02"],
            "frames_analyzed": 1,
            "transcript": None,
        }),
    ):
        res = asyncio.run(
            agent.handle_user_request(
                db_session,
                user_id=user.id,
                conversation=conv,
                prompt="Please summarize this video",
                attached_files=[vid_rec],
                mode="auto",
                use_workspace_fallback=False,
            )
        )
    assert res.status == "completed"
    assert res.artifacts[0]["type"] == "video_analysis"
    assert "Summary result" in res.content

    # Audio attachment transcription flows safely into orchestrator context
    from app.security.file_validation import save_user_file
    stored_audio = save_user_file(user.id, ".wav", b"RIFF" + b"\x00" * 300)
    aud_rec = FileRecord(
        user_id=user.id,
        original_name="note.wav",
        stored_name=stored_audio,
        mime_type="audio/wav",
        size_bytes=304,
        category="upload",
        extracted_text="",
    )
    db_session.add(aud_rec)
    db_session.commit()
    db_session.refresh(aud_rec)

    mock_router = MagicMock()
    mock_router.route_chat = AsyncMock(
        return_value=ProviderChatResponse(
            content="Got your voice note.",
            provider="gemini",
            model_id="mock",
            tokens_in=10,
            tokens_out=10,
        )
    )
    agent2 = AscenAgent(router=mock_router)
    with patch.object(
        ss_mod.speech_service,
        "speech_to_text",
        AsyncMock(return_value="Remember to check the login validation."),
    ):
        res2 = asyncio.run(
            agent2.handle_user_request(
                db_session,
                user_id=user.id,
                conversation=conv,
                prompt="What did my audio note say?",
                attached_files=[aud_rec],
                mode="auto",
                use_workspace_fallback=False,
            )
        )
    assert res2.status == "completed"
    db_session.refresh(aud_rec)
    assert "Remember to check the login validation." in (aud_rec.extracted_text or "")


def test_video_project_ownership_and_max_frames_limit(client, db_session):
    from app.database.models import Project

    alice_headers, _ = register_and_login(client, "vproj_alice@example.com", "Alice")
    bob_headers, _ = register_and_login(client, "vproj_bob@example.com", "Bob")
    alice = db_session.query(User).filter(User.email == "vproj_alice@example.com").first()
    bob = db_session.query(User).filter(User.email == "vproj_bob@example.com").first()

    alice_proj = Project(user_id=alice.id, name="Alice Project")
    bob_proj = Project(user_id=bob.id, name="Bob Project")
    db_session.add_all([alice_proj, bob_proj])
    db_session.commit()
    db_session.refresh(alice_proj)
    db_session.refresh(bob_proj)

    # 1. Upload without project_id succeeds
    no_proj = client.post(
        "/api/v1/multimodal/video/upload",
        files={"file": ("free.mp4", _VALID_MP4, "video/mp4")},
        headers=alice_headers,
    )
    assert no_proj.status_code == 201, no_proj.text
    file_id = no_proj.json()["file_id"]

    # 2. Upload with own project_id succeeds
    own_proj = client.post(
        "/api/v1/multimodal/video/upload",
        files={"file": ("own.mp4", _VALID_MP4, "video/mp4")},
        data={"project_id": alice_proj.id},
        headers=alice_headers,
    )
    assert own_proj.status_code == 201, own_proj.text

    # 3. Upload referencing another user's project_id is rejected (404) and NOT saved
    before_count = db_session.query(FileRecord).count()
    cross_proj = client.post(
        "/api/v1/multimodal/video/upload",
        files={"file": ("stolen.mp4", _VALID_MP4, "video/mp4")},
        data={"project_id": bob_proj.id},
        headers=alice_headers,
    )
    assert cross_proj.status_code == 404
    assert db_session.query(FileRecord).count() == before_count

    # 4. max_frames API limit aligned to 12 (13 -> 422, 12 -> 200)
    assert client.post(f"/api/v1/multimodal/video/{file_id}/summarize?max_frames=13", headers=alice_headers).status_code == 422
    assert client.post(
        f"/api/v1/multimodal/video/{file_id}/ask",
        json={"question": "What is in this video?", "max_frames": 13},
        headers=alice_headers,
    ).status_code == 422

    with patch(
        "app.services.video_service.detect_video_tools",
        return_value={"available": False, "ffmpeg": False, "ffprobe": False, "reason": "ffmpeg missing"},
    ):
        assert client.post(f"/api/v1/multimodal/video/{file_id}/summarize?max_frames=12", headers=alice_headers).status_code == 200
        assert client.post(
            f"/api/v1/multimodal/video/{file_id}/ask",
            json={"question": "What is in this video?", "max_frames": 12},
            headers=alice_headers,
        ).status_code == 200

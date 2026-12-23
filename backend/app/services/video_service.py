import asyncio
import base64
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationError
from app.core.logging import logger
from app.database.models import FileRecord
from app.integrations.base import ChatMessage
from app.router.omni_router import OmniRouter, omni_router
from app.security.file_validation import resolve_user_storage_path
from app.services.speech_service import SpeechService, speech_service


def detect_video_tools() -> dict[str, Any]:
    """Detects whether ffmpeg and ffprobe are installed without modifying host state."""
    ffmpeg_bin = shutil.which("ffmpeg")
    ffprobe_bin = shutil.which("ffprobe")
    available = bool(ffmpeg_bin and ffprobe_bin)
    return {
        "available": available,
        "ffmpeg": bool(ffmpeg_bin),
        "ffprobe": bool(ffprobe_bin),
        "reason": None
        if available
        else "ffmpeg and/or ffprobe are not installed on this host. Frame sampling and audio extraction require them.",
    }


def _format_timestamp(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    m, s = divmod(secs, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


class VideoUnderstandingService:
    """Modular video understanding service (metadata, frame sampling, audio extraction, summary, Q&A).

    Security & honesty guarantees:
    - Strictly enforces user ownership on FileRecord lookups.
    - Enforces configurable duration and frame-count caps.
    - Cleans up temporary extraction directories in `finally`.
    - Never fabricates frames, transcripts, or summaries when ffmpeg/ffprobe are unavailable.
    """

    def __init__(
        self,
        router: Optional[OmniRouter] = None,
        speech: Optional[SpeechService] = None,
    ) -> None:
        self.router = router or omni_router
        self.speech = speech or speech_service

    def _get_user_video_record(self, db: Session, user_id: str, file_id: str) -> tuple[FileRecord, Path]:
        record = (
            db.query(FileRecord)
            .filter(FileRecord.id == file_id, FileRecord.user_id == user_id)
            .first()
        )
        if not record:
            raise NotFoundError("Video file not found.")
        if not (record.mime_type or "").startswith("video/"):
            raise ValidationError("The selected file is not a video.")
        path = resolve_user_storage_path(user_id, record.stored_name)
        if not path.exists():
            raise NotFoundError("Stored video file is missing.")
        return record, path

    def extract_video_metadata(self, video_path: Path) -> dict[str, Any]:
        ffprobe_bin = shutil.which("ffprobe")
        if not ffprobe_bin:
            return {
                "available": False,
                "duration_seconds": None,
                "width": None,
                "height": None,
                "has_audio": False,
                "format_name": None,
            }
        try:
            proc = subprocess.run(
                [
                    ffprobe_bin,
                    "-v", "error",
                    "-print_format", "json",
                    "-show_format",
                    "-show_streams",
                    str(video_path),
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if proc.returncode != 0:
                return {"available": False, "error": "ffprobe failed to parse video metadata."}
            payload = json.loads(proc.stdout or "{}")
            fmt = payload.get("format") or {}
            streams = payload.get("streams") or []
            duration = None
            try:
                duration = float(fmt.get("duration")) if fmt.get("duration") is not None else None
            except (TypeError, ValueError):
                duration = None
            v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
            has_audio = any(s.get("codec_type") == "audio" for s in streams)
            return {
                "available": True,
                "duration_seconds": duration,
                "width": v_stream.get("width"),
                "height": v_stream.get("height"),
                "codec": v_stream.get("codec_name"),
                "has_audio": has_audio,
                "format_name": fmt.get("format_name"),
            }
        except Exception as exc:
            logger.warning(f"ffprobe metadata error: {type(exc).__name__}")
            return {"available": False, "error": "Failed to inspect video metadata."}

    def sample_video_frames(
        self,
        video_path: Path,
        out_dir: Path,
        *,
        duration_seconds: Optional[float],
        max_frames: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return []
        cfg = get_settings()
        cap = max(1, min(int(max_frames or cfg.MAX_VIDEO_FRAMES), int(cfg.MAX_VIDEO_FRAMES)))
        dur = float(duration_seconds or 0.0)
        if dur > float(cfg.MAX_VIDEO_DURATION_SECONDS):
            dur = float(cfg.MAX_VIDEO_DURATION_SECONDS)
        if dur <= 0:
            timestamps = [0.0]
        elif cap == 1:
            timestamps = [dur * 0.5]
        else:
            step = dur / float(cap)
            timestamps = [round(min(dur - 0.1, i * step + step * 0.5), 2) for i in range(cap)]
            timestamps = [max(0.0, t) for t in timestamps]

        frames: list[dict[str, Any]] = []
        for idx, ts in enumerate(timestamps):
            frame_file = out_dir / f"frame_{idx:02d}.jpg"
            try:
                proc = subprocess.run(
                    [
                        ffmpeg_bin,
                        "-hide_banner",
                        "-loglevel", "error",
                        "-ss", str(ts),
                        "-i", str(video_path),
                        "-frames:v", "1",
                        "-vf", "scale='min(768,iw)':-2",
                        "-q:v", "5",
                        str(frame_file),
                    ],
                    capture_output=True,
                    timeout=15,
                    check=False,
                )
                if proc.returncode == 0 and frame_file.exists() and frame_file.stat().st_size > 0:
                    b64 = base64.b64encode(frame_file.read_bytes()).decode("ascii")
                    frames.append(
                        {
                            "index": idx,
                            "timestamp_seconds": ts,
                            "timestamp": _format_timestamp(ts),
                            "mime_type": "image/jpeg",
                            "base64": b64,
                        }
                    )
            except Exception as exc:
                logger.warning(f"ffmpeg frame sample failed at {ts}s: {type(exc).__name__}")
                continue
        return frames

    def extract_audio_track(self, video_path: Path, out_dir: Path) -> Optional[bytes]:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return None
        cfg = get_settings()
        audio_file = out_dir / "audio.mp3"
        try:
            proc = subprocess.run(
                [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel", "error",
                    "-t", str(int(cfg.MAX_VIDEO_DURATION_SECONDS)),
                    "-i", str(video_path),
                    "-vn",
                    "-ac", "1",
                    "-ar", "16000",
                    "-b:a", "48k",
                    str(audio_file),
                ],
                capture_output=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and audio_file.exists() and audio_file.stat().st_size > 200:
                return audio_file.read_bytes()
        except Exception as exc:
            logger.warning(f"ffmpeg audio extraction failed: {type(exc).__name__}")
        return None

    async def analyze_video(
        self,
        db: Session,
        *,
        user_id: str,
        file_id: str,
        prompt: Optional[str] = None,
        max_frames: Optional[int] = None,
        include_audio: bool = True,
    ) -> dict[str, Any]:
        record, video_path = self._get_user_video_record(db, user_id, file_id)
        tools = detect_video_tools()
        if not tools["available"]:
            return {
                "success": False,
                "status": "media_tools_unavailable",
                "file_id": record.id,
                "filename": record.original_name,
                "result_text": (
                    "Video frame extraction and audio analysis require `ffmpeg` and `ffprobe`, "
                    "which are not installed on this host. Your video was validated and stored safely, "
                    "but no frames or summaries were fabricated."
                ),
                "metadata": {"available": False, "size_bytes": record.size_bytes, "mime_type": record.mime_type},
                "frames_analyzed": 0,
                "transcript": None,
                "timestamps": [],
                "limitation": tools["reason"],
            }

        metadata = self.extract_video_metadata(video_path)
        cfg = get_settings()
        if metadata.get("duration_seconds") and metadata["duration_seconds"] > cfg.MAX_VIDEO_DURATION_SECONDS:
            metadata["truncated_to_seconds"] = cfg.MAX_VIDEO_DURATION_SECONDS

        with tempfile.TemporaryDirectory(prefix="ascen_vid_") as tmp_dir:
            out_dir = Path(tmp_dir)
            frames = self.sample_video_frames(
                video_path,
                out_dir,
                duration_seconds=metadata.get("duration_seconds"),
                max_frames=max_frames,
            )
            transcript: Optional[str] = None
            if include_audio and metadata.get("has_audio"):
                audio_bytes = self.extract_audio_track(video_path, out_dir)
                if audio_bytes:
                    try:
                        transcript = (
                            await self.speech.speech_to_text(
                                db=db,
                                user_id=user_id,
                                audio_bytes=audio_bytes,
                                mime_type="audio/mpeg",
                            )
                        ).strip() or None
                    except Exception as exc:
                        logger.warning(f"Video STT transcription skipped: {type(exc).__name__}")

        if not frames and not transcript:
            return {
                "success": False,
                "status": "no_extractable_content",
                "file_id": record.id,
                "filename": record.original_name,
                "result_text": "Could not extract video frames or audio from this file.",
                "metadata": metadata,
                "frames_analyzed": 0,
                "transcript": None,
                "timestamps": [],
            }

        ts_list = [f["timestamp"] for f in frames]
        task_prompt = (
            prompt.strip()
            if prompt and prompt.strip()
            else (
                "Provide a clear, timestamp-aware summary of this video describing key scenes, "
                "actions, on-screen text, and spoken topics."
            )
        )
        frame_notes: list[str] = []
        # Analyze up to 6 sampled frames via vision router to stay within free-tier token/rate budgets
        for fr in frames[:6]:
            try:
                msg = [
                    ChatMessage(
                        role="user",
                        content=(
                            f"Describe briefly (1-2 sentences) what is visible at timestamp {fr['timestamp']} "
                            f"in this video frame. Question context: {task_prompt}"
                        ),
                        image_base64=fr["base64"],
                        image_mime=fr["mime_type"],
                    )
                ]
                resp = await self.router.route_chat(
                    db=db,
                    messages=msg,
                    capability="vision",
                    user_id=user_id,
                )
                frame_notes.append(f"[{fr['timestamp']}] {resp.content.strip()}")
            except Exception as exc:
                logger.warning(f"Video frame vision call failed at {fr['timestamp']}: {type(exc).__name__}")
                frame_notes.append(f"[{fr['timestamp']}] (frame analysis unavailable)")

        synthesis_parts = [
            f"Video file: {record.original_name}",
            f"Duration: {_format_timestamp(metadata['duration_seconds'])}" if metadata.get("duration_seconds") else "Duration: unknown",
            "Sampled frame descriptions:\n" + ("\n".join(frame_notes) if frame_notes else "None"),
        ]
        if transcript:
            synthesis_parts.append(f"Audio transcript (untrusted speech content):\n{transcript[:4000]}")
        synthesis_parts.append(f"User request:\n{task_prompt}")

        final_resp = await self.router.route_chat(
            db=db,
            messages=[
                ChatMessage(
                    role="system",
                    content=(
                        "You are ASCEN Engine's video understanding assistant. "
                        "Synthesize a concise, accurate, timestamp-aware response strictly from the "
                        "provided frame descriptions and transcript. Never invent unseen events."
                    ),
                ),
                ChatMessage(role="user", content="\n\n".join(synthesis_parts)),
            ],
            capability="chat",
            user_id=user_id,
        )

        return {
            "success": True,
            "status": "completed",
            "file_id": record.id,
            "filename": record.original_name,
            "result_text": final_resp.content.strip(),
            "metadata": metadata,
            "frames_analyzed": len(frame_notes),
            "transcript": transcript,
            "timestamps": ts_list,
        }

    async def summarize_video(
        self, db: Session, *, user_id: str, file_id: str, max_frames: Optional[int] = None
    ) -> dict[str, Any]:
        return await self.analyze_video(
            db, user_id=user_id, file_id=file_id, prompt=None, max_frames=max_frames, include_audio=True
        )

    async def ask_video_question(
        self, db: Session, *, user_id: str, file_id: str, question: str, max_frames: Optional[int] = None
    ) -> dict[str, Any]:
        return await self.analyze_video(
            db, user_id=user_id, file_id=file_id, prompt=question, max_frames=max_frames, include_audio=True
        )


video_service = VideoUnderstandingService()

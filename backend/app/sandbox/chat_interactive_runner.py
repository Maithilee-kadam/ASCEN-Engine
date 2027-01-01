"""Chat-only interactive Docker code runner with real runtime stdin detection.

Reuses `docker_runner` helpers read-only without modifying `docker_runner.py`,
`ws.py`, or any Code Workspace infrastructure.

How runtime input detection works for Python:
- Runs the user's script inside the exact same locked-down Docker container
  (`--rm --network none --cap-drop ALL --security-opt no-new-privileges
   --user 65534:65534 --read-only -i`).
- A tiny per-run bootstrap replaces `builtins.input` so whenever `input(prompt)`
  is ACTUALLY reached at runtime, stdout is flushed and a unique per-run nonce
  marker line is emitted on stderr before blocking on `sys.stdin.readline()`.
- Hardcoded inputs, print-only programs, and missing-dependency errors
  (e.g. `ModuleNotFoundError`) NEVER emit the marker and therefore NEVER show
  an input box.
- Multiple sequential `input()` calls (including empty input `""`) keep the
  exact same container/process alive until completion, error, timeout, or cancel.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from app.core.config import get_settings
from app.core.exceptions import AscenException, NotFoundError, ValidationError
from app.core.logging import logger
from app.sandbox.code_execution_service import (
    MAX_SINGLE_SOURCE_BYTES,
    MAX_STDIN_BYTES,
    MAX_TOTAL_SOURCE_BYTES,
    code_execution_service,
    sanitize_source_filename,
)
from app.sandbox.docker_runner import (
    MAX_LOG_CHARS,
    SandboxConfig,
    docker_runner,
    minimal_docker_env,
    redact_secrets,
)
from app.sandbox.execution_interpreter import (
    classify_program_kind,
    collect_output_files,
    snapshot_workspace_files,
)

DEFAULT_INPUT_WAIT_TIMEOUT_SECONDS = 60.0
_MARKER_PREFIX_TMPL = "__ASCEN_IN_{nonce}__:"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def build_interactive_python_bootstrap(entry_file: str, nonce: str) -> str:
    """Builds a minimal in-container Python bootstrap hooking `builtins.input` and `sys.stdin`."""
    marker = _MARKER_PREFIX_TMPL.format(nonce=nonce)
    return (
        "import builtins, json, runpy, sys\n"
        f"_ASCEN_MARKER = {marker!r}\n"
        f"_ASCEN_ENTRY = {entry_file!r}\n"
        "_ascen_orig_argv = list(sys.argv[1:])\n"
        "_ascen_raw_stdin = sys.stdin\n"
        "def _ascen_emit_prompt(prompt=''):\n"
        "    try:\n"
        "        sys.stdout.flush()\n"
        "    except Exception:\n"
        "        pass\n"
        "    sys.stderr.write('\\n' + _ASCEN_MARKER + json.dumps(str(prompt)) + '\\n')\n"
        "    sys.stderr.flush()\n"
        "def _ascen_input(prompt=''):\n"
        "    _ascen_emit_prompt(prompt)\n"
        "    line = _ascen_raw_stdin.readline()\n"
        "    if line == '':\n"
        "        raise EOFError('EOF when reading a line')\n"
        "    return line.rstrip('\\r\\n')\n"
        "class _AscenStdinProxy:\n"
        "    def __init__(self, raw):\n"
        "        self._raw = raw\n"
        "        self.encoding = getattr(raw, 'encoding', 'utf-8')\n"
        "        self.errors = getattr(raw, 'errors', 'replace')\n"
        "        self.buffer = getattr(raw, 'buffer', None)\n"
        "    def isatty(self):\n"
        "        return False\n"
        "    def readable(self):\n"
        "        return True\n"
        "    def readline(self, size=-1):\n"
        "        _ascen_emit_prompt('Enter input:')\n"
        "        return self._raw.readline() if size in (-1, None) else self._raw.readline(size)\n"
        "    def read(self, size=-1):\n"
        "        _ascen_emit_prompt('Enter input:')\n"
        "        if size not in (-1, None):\n"
        "            return self._raw.read(size)\n"
        "        line = self._raw.readline()\n"
        "        return line\n"
        "    def readlines(self, hint=-1):\n"
        "        _ascen_emit_prompt('Enter input:')\n"
        "        line = self._raw.readline()\n"
        "        return [line] if line else []\n"
        "    def __iter__(self):\n"
        "        return self\n"
        "    def __next__(self):\n"
        "        _ascen_emit_prompt('Enter input (leave blank to finish):')\n"
        "        line = self._raw.readline()\n"
        "        if not line or line in ('\\n', '\\r\\n'):\n"
        "            raise StopIteration\n"
        "        return line\n"
        "    def __getattr__(self, name):\n"
        "        return getattr(self._raw, name)\n"
        "builtins.input = _ascen_input\n"
        "sys.stdin = _AscenStdinProxy(_ascen_raw_stdin)\n"
        "sys.argv = [_ASCEN_ENTRY] + _ascen_orig_argv\n"
        "sys.path.insert(0, '.')\n"
        "runpy.run_path(_ASCEN_ENTRY, run_name='__main__')\n"
    )


@dataclass
class InteractiveSession:
    execution_id: str
    user_id: str
    container_name: str
    nonce: str
    proc: Optional[asyncio.subprocess.Process] = None
    awaiting_input: bool = False
    input_seq: int = 0
    input_prompt: str = ""
    received_inputs: list[str] = field(default_factory=list)
    active: bool = True
    cancelled: bool = False
    timed_out: bool = False
    timeout_reason: str = ""
    last_activity: float = field(default_factory=time.monotonic)
    input_deadline: Optional[float] = None
    run_deadline: Optional[float] = None
    stdout_parts: list[str] = field(default_factory=list)
    stderr_parts: list[str] = field(default_factory=list)
    stdout_bytes: int = 0
    stderr_bytes: int = 0
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    final_status: Optional[str] = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    wake_event: asyncio.Event = field(default_factory=asyncio.Event)

    def append_stdout(self, text: str, max_bytes: int) -> str:
        if not text:
            return ""
        b = text.encode("utf-8", errors="replace")
        remaining = max_bytes - self.stdout_bytes
        if remaining <= 0:
            self.stdout_truncated = True
            return ""
        if len(b) > remaining:
            b = b[:remaining]
            text = b.decode("utf-8", errors="ignore")
            self.stdout_truncated = True
        self.stdout_bytes += len(b)
        self.stdout_parts.append(text)
        return text

    def append_stderr(self, text: str, max_bytes: int) -> str:
        if not text:
            return ""
        b = text.encode("utf-8", errors="replace")
        remaining = max_bytes - self.stderr_bytes
        if remaining <= 0:
            self.stderr_truncated = True
            return ""
        if len(b) > remaining:
            b = b[:remaining]
            text = b.decode("utf-8", errors="ignore")
            self.stderr_truncated = True
        self.stderr_bytes += len(b)
        self.stderr_parts.append(text)
        return text


class ChatInteractiveRunner:
    """Tracks active Chat-only interactive Docker Python executions."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._sessions: dict[str, InteractiveSession] = {}
        self._ended_ids: dict[str, str] = {}  # execution_id -> user_id (bounded LRU-ish)

    def _register(self, sess: InteractiveSession) -> None:
        with self._guard:
            self._sessions[sess.execution_id] = sess

    def _unregister(self, sess: InteractiveSession) -> None:
        with self._guard:
            self._sessions.pop(sess.execution_id, None)
            self._ended_ids[sess.execution_id] = sess.user_id
            if len(self._ended_ids) > 500:
                oldest = next(iter(self._ended_ids))
                self._ended_ids.pop(oldest, None)

    def get_active(self, execution_id: str) -> Optional[InteractiveSession]:
        with self._guard:
            return self._sessions.get(execution_id)

    def has_ended(self, execution_id: str, user_id: str) -> bool:
        with self._guard:
            return self._ended_ids.get(execution_id) == user_id

    async def submit_input(
        self,
        *,
        user_id: str,
        execution_id: str,
        value: str,
        input_wait_timeout: float = DEFAULT_INPUT_WAIT_TIMEOUT_SECONDS,
        run_timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Writes one line of stdin (empty string allowed) into the live container."""
        sess = self.get_active(execution_id)
        if sess is None:
            if self.has_ended(execution_id, user_id):
                raise AscenException(
                    "This execution has already ended and can no longer accept input.",
                    status_code=409,
                    error_code="execution_ended",
                )
            raise NotFoundError("Active execution session not found.")

        if sess.user_id != user_id:
            raise NotFoundError("Active execution session not found.")

        raw_val = "" if value is None else str(value)
        if len(raw_val.encode("utf-8", errors="replace")) > MAX_STDIN_BYTES:
            raise ValidationError("Input (stdin) exceeds 64 KB limit.")
        # Single-line response matching `input()`; strip embedded CR/LF safely
        clean_line = raw_val.replace("\r\n", "\n").replace("\r", "").split("\n", 1)[0]

        async with sess.lock:
            if not sess.active or sess.cancelled or sess.timed_out or sess.proc is None:
                raise AscenException(
                    "This execution has already ended and can no longer accept input.",
                    status_code=409,
                    error_code="execution_ended",
                )
            if not sess.awaiting_input:
                raise AscenException(
                    "This execution is not currently waiting for input.",
                    status_code=409,
                    error_code="not_awaiting_input",
                )
            if sess.proc.stdin is None or sess.proc.stdin.is_closing():
                raise AscenException(
                    "Input stream is already closed.",
                    status_code=409,
                    error_code="execution_ended",
                )

            try:
                sess.proc.stdin.write((clean_line + "\n").encode("utf-8", errors="replace"))
                await sess.proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError):
                raise AscenException(
                    "The running process closed before receiving input.",
                    status_code=409,
                    error_code="execution_ended",
                )

            sess.awaiting_input = False
            sess.input_prompt = ""
            sess.received_inputs.append(clean_line)
            now = time.monotonic()
            sess.last_activity = now
            sess.input_deadline = None
            sess.run_deadline = now + max(float(run_timeout), 1.0)
            sess.wake_event.set()
            return {
                "accepted": True,
                "execution_id": execution_id,
                "input_seq": sess.input_seq,
            }

    async def cancel_session(self, *, user_id: str, execution_id: str) -> bool:
        """Cancels an active interactive session if owned by `user_id`."""
        sess = self.get_active(execution_id)
        if sess is None or sess.user_id != user_id:
            return False
        sess.cancelled = True
        sess.active = False
        sess.awaiting_input = False
        sess.wake_event.set()
        if sess.proc and sess.proc.stdin and not sess.proc.stdin.is_closing():
            try:
                sess.proc.stdin.close()
            except Exception:
                pass
        try:
            await docker_runner._force_remove_container(sess.container_name)
        except Exception:
            pass
        if sess.proc and sess.proc.returncode is None:
            try:
                sess.proc.kill()
            except ProcessLookupError:
                pass
        return True

    async def stream_python_execution(
        self,
        *,
        user_id: str,
        exec_id: str,
        adapter: Any,
        sanitized_files: dict[str, str],
        prepared: Any,
        cli_args: list[str],
        run_timeout: int = 10,
        input_wait_timeout: float = DEFAULT_INPUT_WAIT_TIMEOUT_SECONDS,
        command_override: Optional[list[str]] = None,
        extra_env_override: Optional[dict[str, str]] = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Runs a Python program interactively inside isolated Docker, yielding live events:

        - {"type": "stdout", "delta": "..."}
        - {"type": "stderr", "delta": "..."}
        - {"type": "input_request", "prompt": "...", "input_seq": int}
        - {"type": "final", "result": {...}}
        """
        nonce = secrets.token_hex(12)
        marker_prefix = _MARKER_PREFIX_TMPL.format(nonce=nonce)
        container_name = f"ascen-chat-{exec_id[:16]}"
        profile = adapter.resource_profile
        max_bytes = int(profile.max_output_bytes or MAX_LOG_CHARS)
        exec_dir: Optional[Path] = None
        start = time.perf_counter()

        sess = InteractiveSession(
            execution_id=exec_id,
            user_id=user_id,
            container_name=container_name,
            nonce=nonce,
            run_deadline=time.monotonic() + max(int(run_timeout), 1),
        )
        self._register(sess)
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        bg_tasks: list[asyncio.Task[Any]] = []
        output_files: list[dict[str, Any]] = []
        pre_run_snapshot: dict[str, Any] = {}

        try:
            exec_dir = code_execution_service._prepare_temp_dir(user_id, exec_id, prepared.files)
            safe_dir = docker_runner.validate_workspace_path(user_id, exec_dir)
            pre_run_snapshot = snapshot_workspace_files(exec_dir)

            if command_override is not None:
                cmd = list(command_override)
            else:
                bootstrap = build_interactive_python_bootstrap(prepared.entry_file, nonce)
                cmd = ["python", "-u", "-c", bootstrap, *cli_args]

            extra_env = dict(adapter.cache_env or {})
            extra_env["PYTHONUNBUFFERED"] = "1"
            if extra_env_override:
                extra_env.update(extra_env_override)

            cfg = SandboxConfig(
                image=adapter.image,
                command=cmd,
                cpu_limit=profile.cpu_limit,
                memory_limit=profile.memory_limit,
                pids_limit=profile.pids_limit,
                timeout_seconds=max(int(run_timeout), 1),
                allow_network=False,
                read_only_root=True,
                writable_mount=True,
                extra_env=extra_env,
                tmpfs_size=profile.tmpfs_size,
                stdin_data="",  # triggers `-i` inside docker_runner.build_docker_args()
                entrypoint=adapter.entrypoint,
                max_output_bytes=max_bytes,
            )

            args = docker_runner.build_docker_args(
                container_name=container_name,
                workspace_dir=safe_dir,
                config=cfg,
            )
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=minimal_docker_env(),
            )
            sess.proc = proc

            async def _read_stdout() -> None:
                assert proc.stdout is not None
                try:
                    while True:
                        chunk = await proc.stdout.read(2048)
                        if not chunk:
                            break
                        text = chunk.decode("utf-8", errors="replace")
                        safe = redact_secrets(text)
                        kept = sess.append_stdout(safe, max_bytes)
                        if kept:
                            await queue.put({"type": "stdout", "delta": kept})
                except Exception:
                    pass

            async def _read_stderr() -> None:
                assert proc.stderr is not None
                line_buf = ""
                try:
                    while True:
                        chunk = await proc.stderr.read(2048)
                        if not chunk:
                            break
                        line_buf += chunk.decode("utf-8", errors="replace")
                        # Process complete lines so marker detection is exact and never leaks partial markers
                        while "\n" in line_buf:
                            line, line_buf = line_buf.split("\n", 1)
                            stripped = line.strip("\r")
                            if stripped.startswith(marker_prefix):
                                raw_json = stripped[len(marker_prefix):]
                                try:
                                    prompt_text = str(json.loads(raw_json))
                                except Exception:
                                    prompt_text = ""
                                async with sess.lock:
                                    if not sess.cancelled and not sess.timed_out:
                                        sess.awaiting_input = True
                                        sess.input_seq += 1
                                        sess.input_prompt = prompt_text[:500]
                                        sess.run_deadline = None
                                        sess.input_deadline = time.monotonic() + float(input_wait_timeout)
                                        seq_now = sess.input_seq
                                        sess.wake_event.set()
                                        await queue.put(
                                            {
                                                "type": "input_request",
                                                "prompt": sess.input_prompt,
                                                "input_seq": seq_now,
                                            }
                                        )
                            else:
                                # Flush any normal stderr line immediately
                                safe = redact_secrets(line + "\n")
                                kept = sess.append_stderr(safe, max_bytes)
                                if kept:
                                    await queue.put({"type": "stderr", "delta": kept})
                        # Guard against unbounded no-newline stderr floods while never flushing a marker prefix
                        if len(line_buf) > 4096 and not line_buf.lstrip("\r").startswith(marker_prefix[:12]):
                            safe = redact_secrets(line_buf)
                            line_buf = ""
                            kept = sess.append_stderr(safe, max_bytes)
                            if kept:
                                await queue.put({"type": "stderr", "delta": kept})
                    if line_buf:
                        stripped = line_buf.strip("\r")
                        if stripped.startswith(marker_prefix):
                            raw_json = stripped[len(marker_prefix):]
                            try:
                                prompt_text = str(json.loads(raw_json))
                            except Exception:
                                prompt_text = ""
                            async with sess.lock:
                                if not sess.cancelled and not sess.timed_out:
                                    sess.awaiting_input = True
                                    sess.input_seq += 1
                                    sess.input_prompt = prompt_text[:500]
                                    sess.run_deadline = None
                                    sess.input_deadline = time.monotonic() + float(input_wait_timeout)
                                    seq_now = sess.input_seq
                                    sess.wake_event.set()
                                    await queue.put(
                                        {
                                            "type": "input_request",
                                            "prompt": sess.input_prompt,
                                            "input_seq": seq_now,
                                        }
                                    )
                        else:
                            safe = redact_secrets(line_buf)
                            kept = sess.append_stderr(safe, max_bytes)
                            if kept:
                                await queue.put({"type": "stderr", "delta": kept})
                except Exception:
                    pass

            async def _watchdog() -> None:
                while sess.active and proc.returncode is None:
                    now = time.monotonic()
                    if sess.cancelled:
                        return
                    if sess.awaiting_input and sess.input_deadline is not None and now >= sess.input_deadline:
                        sess.timed_out = True
                        sess.active = False
                        sess.awaiting_input = False
                        sess.timeout_reason = f"Timed out waiting for user input ({int(input_wait_timeout)}s)."
                        await docker_runner._force_remove_container(container_name)
                        if proc.returncode is None:
                            try:
                                proc.kill()
                            except ProcessLookupError:
                                pass
                        return
                    if not sess.awaiting_input and sess.run_deadline is not None and now >= sess.run_deadline:
                        sess.timed_out = True
                        sess.active = False
                        sess.timeout_reason = f"Isolated execution exceeded timeout ({int(run_timeout)}s) and was terminated."
                        await docker_runner._force_remove_container(container_name)
                        if proc.returncode is None:
                            try:
                                proc.kill()
                            except ProcessLookupError:
                                pass
                        return
                    sess.wake_event.clear()
                    try:
                        await asyncio.wait_for(sess.wake_event.wait(), timeout=0.1)
                    except asyncio.TimeoutError:
                        pass

            stdout_task = asyncio.create_task(_read_stdout())
            stderr_task = asyncio.create_task(_read_stderr())
            watch_task = asyncio.create_task(_watchdog())
            bg_tasks.extend([stdout_task, stderr_task, watch_task])

            async def _wait_exit() -> None:
                try:
                    await proc.wait()
                finally:
                    await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
                    sess.active = False
                    sess.awaiting_input = False
                    sess.wake_event.set()
                    await queue.put(None)

            wait_task = asyncio.create_task(_wait_exit())
            bg_tasks.append(wait_task)

            while True:
                evt = await queue.get()
                if evt is None:
                    break
                yield evt

            await watch_task
            if exec_dir is not None:
                output_files = collect_output_files(exec_dir, pre_run_snapshot)

            duration_ms = int((time.perf_counter() - start) * 1000)
            stdout_final = redact_secrets("".join(sess.stdout_parts))
            stderr_final = redact_secrets("".join(sess.stderr_parts))
            if sess.cancelled:
                status = "cancelled"
                err_msg = "Execution cancelled by user."
            elif sess.timed_out:
                status = "timeout"
                err_msg = sess.timeout_reason or "Execution timed out."
            elif proc.returncode == 0:
                status = "passed"
                err_msg = None
            else:
                status = "failed"
                err_msg = "Verification command exited with non-zero status."

            yield {
                "type": "final",
                "result": {
                    "status": status,
                    "isolated": True,
                    "network_enabled": False,
                    "exit_code": proc.returncode,
                    "stdout": stdout_final,
                    "stderr": stderr_final,
                    "stdout_truncated": sess.stdout_truncated,
                    "stderr_truncated": sess.stderr_truncated,
                    "timed_out": sess.timed_out,
                    "duration_ms": duration_ms,
                    "error_message": err_msg,
                    "received_inputs": list(sess.received_inputs),
                    "needs_input": bool(sess.received_inputs) or sess.input_seq > 0,
                    "output_files": output_files,
                },
            }
        except asyncio.CancelledError:
            sess.cancelled = True
            sess.active = False
            sess.awaiting_input = False
            await docker_runner._force_remove_container(container_name)
            if sess.proc and sess.proc.returncode is None:
                try:
                    sess.proc.kill()
                except ProcessLookupError:
                    pass
            raise
        except Exception as exc:
            logger.warning(f"Interactive chat exec error [{exec_id[:8]}]: {type(exc).__name__}")
            await docker_runner._force_remove_container(container_name)
            yield {
                "type": "final",
                "result": {
                    "status": "error",
                    "isolated": False,
                    "network_enabled": False,
                    "exit_code": None,
                    "stdout": redact_secrets("".join(sess.stdout_parts)),
                    "stderr": redact_secrets("".join(sess.stderr_parts)),
                    "stdout_truncated": sess.stdout_truncated,
                    "stderr_truncated": sess.stderr_truncated,
                    "timed_out": False,
                    "duration_ms": int((time.perf_counter() - start) * 1000),
                    "error_message": "Isolated interactive execution encountered an unexpected error.",
                    "received_inputs": list(sess.received_inputs),
                    "needs_input": bool(sess.received_inputs) or sess.input_seq > 0,
                    "output_files": [],
                },
            }
        finally:
            sess.active = False
            sess.awaiting_input = False
            sess.wake_event.set()
            for t in bg_tasks:
                if not t.done():
                    t.cancel()
            if bg_tasks:
                await asyncio.gather(*bg_tasks, return_exceptions=True)
            if sess.proc and sess.proc.stdin and not sess.proc.stdin.is_closing():
                try:
                    sess.proc.stdin.close()
                except Exception:
                    pass
            self._unregister(sess)
            code_execution_service._cleanup_temp_dir(exec_dir)


chat_interactive_runner = ChatInteractiveRunner()

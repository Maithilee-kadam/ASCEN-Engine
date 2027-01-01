import asyncio
import json
import sys
import uuid

import pytest

from app.core.exceptions import AscenException, NotFoundError
from app.sandbox.chat_interactive_runner import (
    ChatInteractiveRunner,
    build_interactive_python_bootstrap,
)
from app.sandbox.docker_runner import SandboxConfig, docker_runner
from app.sandbox.language_adapters import language_adapter_registry
from tests.conftest import register_and_login


def _parse_sse(raw_text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        ename = "message"
        data_lines = []
        for line in block.splitlines():
            if line.startswith("event:"):
                ename = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((ename, json.loads("\n".join(data_lines))))
    return events


def _patch_docker_to_python_subprocess(monkeypatch, tmp_path):
    """Routes ONLY the `docker run ...` argv builder in chat_interactive_runner
    to the local test interpreter so tests deterministically exercise the real
    interactive bootstrap, pipes, nonce protocol, timeout, cancel, and PID checks
    without requiring external Docker pulls."""
    from app.sandbox import chat_interactive_runner as cir_mod

    captured_configs: list[list[str]] = []

    def _fake_build_docker_args(*, container_name, workspace_dir, config: SandboxConfig):
        # Verify strict isolation flags would be enforced by real build_docker_args!
        real_args = orig_build_args(
            container_name=container_name, workspace_dir=workspace_dir, config=config
        )
        captured_configs.append(real_args)
        # Swap only the launcher prefix to run the exact same python `-u -c <bootstrap>` in workspace_dir
        assert config.command[0] == "python"
        return [sys.executable, *config.command[1:]]

    orig_build_args = docker_runner.build_docker_args
    orig_create_sub = asyncio.create_subprocess_exec

    async def _fake_create_sub(*args, **kwargs):
        # Ensure cwd points inside the isolated per-run workspace
        kwargs["cwd"] = str(last_dir["dir"])
        return await orig_create_sub(*args, **kwargs)

    last_dir: dict = {}
    orig_validate = docker_runner.validate_workspace_path

    def _fake_validate(user_id, workspace_dir):
        res = orig_validate(user_id, workspace_dir)
        last_dir["dir"] = res
        return res

    async def _noop_force_rm(_name):
        return None

    monkeypatch.setattr(cir_mod.docker_runner, "build_docker_args", _fake_build_docker_args)
    monkeypatch.setattr(cir_mod.docker_runner, "validate_workspace_path", _fake_validate)
    monkeypatch.setattr(cir_mod.docker_runner, "_force_remove_container", _noop_force_rm)
    monkeypatch.setattr(cir_mod.asyncio, "create_subprocess_exec", _fake_create_sub)
    return captured_configs


@pytest.mark.asyncio
async def test_hardcoded_and_no_input_programs_never_request_stdin(monkeypatch, tmp_path):
    captured = _patch_docker_to_python_subprocess(monkeypatch, tmp_path)
    runner = ChatInteractiveRunner()
    adapter = language_adapter_registry.get("python")

    for code, expected in (
        ("numbers = [10, 20, 30]\nprint(sum(numbers))\n", "60"),
        ("a = 10\nb = 20\nprint(a + b)\n", "30"),
    ):
        files = {"main.py": code}
        prepared = adapter.prepare_sources(files, None)
        events = [
            e
            async for e in runner.stream_python_execution(
                user_id="user-1",
                exec_id=str(uuid.uuid4()),
                adapter=adapter,
                sanitized_files=files,
                prepared=prepared,
                cli_args=[],
                run_timeout=10,
            )
        ]
        types = [e["type"] for e in events]
        assert "input_request" not in types
        assert events[-1]["type"] == "final"
        res = events[-1]["result"]
        assert res["status"] == "passed"
        assert res["stdout"].strip() == expected
        assert res["needs_input"] is False

    # Verify real Docker isolation flags were constructed (network none, cap-drop ALL, read-only, -i)
    for argv in captured:
        assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
        assert "--cap-drop" in argv and "ALL" in argv
        assert "--read-only" in argv
        assert "-i" in argv


@pytest.mark.asyncio
async def test_single_and_multiple_sequential_inputs_same_process_pid(monkeypatch, tmp_path):
    _patch_docker_to_python_subprocess(monkeypatch, tmp_path)
    runner = ChatInteractiveRunner()
    adapter = language_adapter_registry.get("python")
    exec_id = str(uuid.uuid4())
    code = (
        "import os\n"
        "print('START', os.getpid())\n"
        "name = input('Enter your name: ')\n"
        "age = input('Enter your age: ')\n"
        "print('AFTER', os.getpid(), name, age)\n"
    )
    files = {"main.py": code}
    prepared = adapter.prepare_sources(files, None)

    seen_prompts: list[str] = []
    final_res = None
    async for evt in runner.stream_python_execution(
        user_id="user-seq",
        exec_id=exec_id,
        adapter=adapter,
        sanitized_files=files,
        prepared=prepared,
        cli_args=[],
        run_timeout=10,
    ):
        if evt["type"] == "input_request":
            seen_prompts.append(evt["prompt"])
            reply = "Alice" if evt["input_seq"] == 1 else "28"
            ack = await runner.submit_input(user_id="user-seq", execution_id=exec_id, value=reply)
            assert ack["accepted"] is True
        elif evt["type"] == "final":
            final_res = evt["result"]

    assert seen_prompts == ["Enter your name: ", "Enter your age: "]
    assert final_res is not None
    assert final_res["status"] == "passed"
    assert final_res["received_inputs"] == ["Alice", "28"]
    lines = [ln.strip() for ln in final_res["stdout"].splitlines() if ln.strip()]
    start_pid = lines[0].split()[1]
    after_parts = lines[1].split()
    assert after_parts[0] == "AFTER"
    assert after_parts[1] == start_pid  # exact same running process resumed!
    assert after_parts[2:] == ["Alice", "28"]

    # Late input after completion MUST be rejected with 409!
    with pytest.raises(AscenException) as exc:
        await runner.submit_input(user_id="user-seq", execution_id=exec_id, value="late")
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_empty_input_and_missing_dependency_error(monkeypatch, tmp_path):
    _patch_docker_to_python_subprocess(monkeypatch, tmp_path)
    runner = ChatInteractiveRunner()
    adapter = language_adapter_registry.get("python")

    # 1. Empty string input works cleanly
    exec_id = str(uuid.uuid4())
    code_empty = "val = input('Optional: ')\nprint('GOT:' + repr(val))\n"
    files = {"main.py": code_empty}
    prepared = adapter.prepare_sources(files, None)
    final_empty = None
    async for evt in runner.stream_python_execution(
        user_id="user-emp",
        exec_id=exec_id,
        adapter=adapter,
        sanitized_files=files,
        prepared=prepared,
        cli_args=[],
        run_timeout=10,
    ):
        if evt["type"] == "input_request":
            await runner.submit_input(user_id="user-emp", execution_id=exec_id, value="")
        elif evt["type"] == "final":
            final_empty = evt["result"]
    assert final_empty["status"] == "passed"
    assert "GOT:''" in final_empty["stdout"]

    # 2. Missing dependency shows real error and NEVER triggers input_request
    dep_code = "from nonexistent_pkg_xyz_123 import LinearRegression\n"
    dep_files = {"main.py": dep_code}
    dep_prep = adapter.prepare_sources(dep_files, None)
    dep_events = [
        e
        async for e in runner.stream_python_execution(
            user_id="user-dep",
            exec_id=str(uuid.uuid4()),
            adapter=adapter,
            sanitized_files=dep_files,
            prepared=dep_prep,
            cli_args=[],
            run_timeout=10,
        )
    ]
    assert "input_request" not in [e["type"] for e in dep_events]
    dep_final = dep_events[-1]["result"]
    assert dep_final["status"] == "failed"
    assert "ModuleNotFoundError" in dep_final["stderr"]


@pytest.mark.asyncio
async def test_timeout_and_cancel_while_waiting_and_late_input_rejected(monkeypatch, tmp_path):
    _patch_docker_to_python_subprocess(monkeypatch, tmp_path)
    runner = ChatInteractiveRunner()
    adapter = language_adapter_registry.get("python")
    files = {"main.py": "x = input('Wait: ')\nprint(x)\n"}
    prepared = adapter.prepare_sources(files, None)

    # 1. Timeout while waiting for input
    t_id = str(uuid.uuid4())
    t_events = [
        e
        async for e in runner.stream_python_execution(
            user_id="user-to",
            exec_id=t_id,
            adapter=adapter,
            sanitized_files=files,
            prepared=prepared,
            cli_args=[],
            run_timeout=5,
            input_wait_timeout=0.5,
        )
    ]
    assert any(e["type"] == "input_request" for e in t_events)
    assert t_events[-1]["result"]["status"] == "timeout"
    assert t_events[-1]["result"]["timed_out"] is True
    with pytest.raises(AscenException) as exc_to:
        await runner.submit_input(user_id="user-to", execution_id=t_id, value="too late")
    assert exc_to.value.status_code == 409

    # 2. Cancellation while waiting for input + wrong user cannot submit/cancel
    c_id = str(uuid.uuid4())
    c_events = []
    async for evt in runner.stream_python_execution(
        user_id="user-own",
        exec_id=c_id,
        adapter=adapter,
        sanitized_files=files,
        prepared=prepared,
        cli_args=[],
        run_timeout=10,
        input_wait_timeout=30.0,
    ):
        c_events.append(evt)
        if evt["type"] == "input_request":
            # Another user cannot submit or cancel
            with pytest.raises(NotFoundError):
                await runner.submit_input(user_id="user-other", execution_id=c_id, value="hijack")
            assert await runner.cancel_session(user_id="user-other", execution_id=c_id) is False
            assert await runner.cancel_session(user_id="user-own", execution_id=c_id) is True

    assert c_events[-1]["result"]["status"] == "cancelled"
    with pytest.raises(AscenException) as exc_c:
        await runner.submit_input(user_id="user-own", execution_id=c_id, value="after cancel")
    assert exc_c.value.status_code == 409


def test_code_execution_stream_and_stdin_api_auth_and_sse(client, monkeypatch, tmp_path):
    headers_a, _ = register_and_login(client, email="execs_a@example.com", name="ExecA")
    headers_b, _ = register_and_login(client, email="execs_b@example.com", name="ExecB")

    # Unauth blocked
    assert client.post("/api/v1/code-execution/run/stream", json={"language": "python", "code": "print(1)"}).status_code == 401
    assert client.post("/api/v1/code-execution/fake-id/stdin", json={"input": "x"}).status_code == 401

    # Mock Docker availability & image presence + route interactive runner to local subprocess
    from app.sandbox import code_execution_service as ces_mod

    async def _avail():
        return {"available": True}

    async def _images():
        return {"python:3.12-slim"}

    monkeypatch.setattr(ces_mod.code_execution_service.runner, "detect_availability_async", _avail)
    monkeypatch.setattr(ces_mod.code_execution_service.runner, "list_local_images_async", _images)
    _patch_docker_to_python_subprocess(monkeypatch, tmp_path)

    resp = client.post(
        "/api/v1/code-execution/run/stream",
        json={"language": "python", "code": "numbers = [10, 20, 30]\nprint(sum(numbers))"},
        headers=headers_a,
    )
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]
    events = _parse_sse(resp.text)
    names = [e[0] for e in events]
    assert names[0] == "start"
    assert "input_request" not in names
    assert "stdout" in names
    assert names[-1] == "done"
    assert events[-1][1]["status"] == "passed"
    assert events[-1][1]["stdout"].strip() == "60"

    # Submitting late stdin after execution ended -> 409 for owner, 404 for another user
    done_exec_id = events[-1][1]["execution_id"]
    assert client.post(f"/api/v1/code-execution/{done_exec_id}/stdin", json={"input": "late"}, headers=headers_a).status_code == 409
    assert client.post(f"/api/v1/code-execution/{done_exec_id}/stdin", json={"input": "steal"}, headers=headers_b).status_code == 404

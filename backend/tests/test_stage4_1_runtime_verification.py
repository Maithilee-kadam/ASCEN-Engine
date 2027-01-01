"""Stage 4.1: Real Runtime Verification and Honest Completion Gate regression tests.

Covers:
1. Python (FastAPI & Flask) runtime startup success and failure.
2. Node.js (Express) runtime startup success and failure.
3. Java / Spring Boot (Maven & Gradle) runtime startup success and failure.
4. Readiness timeout, non-zero container exit, HTTP 500 failure, and generic 404 rejection.
5. Missing offline dependencies and Docker-unavailable behavior (no host execution fallback).
6. Docker security invariant preservation on every runtime SandboxConfig.
7. Web/API completion gate requiring runtime verification for FULLY_VERIFIED.
8. Non-web CLI/library projects not requiring HTTP checks.
9. Clear FULLY_VERIFIED vs BUILD_VERIFIED vs UNCOMPILED vs PARTIALLY_VERIFIED distinctions.
10. Structured runtime verification fields, secret redaction, and diagnosis integration.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

import pytest

from app.agent.autonomous import evaluate_completion_gate
from app.agent.project_builder import resolve_honest_completion_status
from app.sandbox.docker_runner import DockerSandboxRunner, ExecutionResult, SandboxConfig
from app.sandbox.runtime_registry import ALLOWED_CONTAINER_IMAGES
from app.sandbox.universal_verifier import (
    STATUS_FAILED,
    STATUS_NOT_APPLICABLE,
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    VERIFICATION_BUILD_VERIFIED,
    VERIFICATION_FAILED,
    VERIFICATION_FULLY_VERIFIED,
    VERIFICATION_PARTIALLY_VERIFIED,
    VERIFICATION_UNCOMPILED,
    UniversalVerificationEngine,
    _API_RUNTIME_RESULT_MARKER,
    _RUNTIME_RESULT_MARKER,
    _discover_runtime_probe_paths,
    render_verification_report_markdown,
)


def _marker(payload: dict[str, Any]) -> str:
    return f"{_RUNTIME_RESULT_MARKER}{json.dumps(payload)}\n"


def _api_marker(payload: dict[str, Any]) -> str:
    return f"{_API_RUNTIME_RESULT_MARKER}{json.dumps(payload)}\n"


class _FakeRuntimeRunner:
    """Isolated mock DockerSandboxRunner recording every SandboxConfig without touching Docker."""

    def __init__(
        self,
        *,
        available: bool = True,
        runtime_result: Optional[ExecutionResult] = None,
        fail_build: bool = False,
        fail_tests: bool = False,
    ) -> None:
        self.available = available
        self.runtime_result = runtime_result
        self.fail_build = fail_build
        self.fail_tests = fail_tests
        self.seen_configs: list[SandboxConfig] = []

    def detect_availability(self) -> dict[str, Any]:
        return (
            {"available": True, "mode": "docker_isolated"}
            if self.available
            else {"available": False, "mode": "static_only", "reason": "Docker daemon unavailable."}
        )

    async def execute_in_sandbox(
        self,
        *,
        user_id: str,
        workspace_dir: Path,
        config: SandboxConfig,
        execution_id: Optional[str] = None,
    ) -> ExecutionResult:
        self.seen_configs.append(config)
        cmd_str = " ".join(config.command)
        is_api_cmd = (
            _API_RUNTIME_RESULT_MARKER in cmd_str
            or "ascen-spring-api.log" in cmd_str
            or (config.timeout_seconds == 60 and any(k in cmd_str for k in ("exec(base64", "eval(Buffer.from")))
        )
        if is_api_cmd:
            return ExecutionResult(
                execution_id="api-ok",
                status="passed",
                isolated=True,
                exit_code=0,
                stdout=_api_marker({
                    "status": STATUS_PASSED,
                    "stack": "api",
                    "duration_ms": 180,
                    "error_summary": None,
                    "checks": [{
                        "status": STATUS_PASSED,
                        "stack": "api",
                        "path": "/",
                        "method": "GET",
                        "category": "endpoint_get",
                        "expected_status": [200],
                        "actual_status": 200,
                        "content_type": "application/json",
                        "contract_valid": True,
                        "response_summary": '{"ok": true}',
                        "duration_ms": 12,
                        "skip_reason": None,
                        "error_detail": None,
                    }],
                }),
                duration_ms=200,
                image=config.image,
                network_enabled=config.allow_network,
            )
        if any(k in cmd_str for k in (_RUNTIME_RESULT_MARKER, "exec(base64", "eval(Buffer.from", "ascen-spring-runtime.log")):
            if self.runtime_result is not None:
                return self.runtime_result
            return ExecutionResult(
                execution_id="rt-ok",
                status="passed",
                isolated=True,
                exit_code=0,
                stdout=_marker({
                    "stack": "fastapi",
                    "startup_category": "asgi_uvicorn",
                    "ready": True,
                    "http_status": 200,
                    "probe_path": "/openapi.json",
                    "timed_out": False,
                    "duration_ms": 320,
                    "error": None,
                }),
                duration_ms=350,
                image=config.image,
                network_enabled=config.allow_network,
            )
        if self.fail_build and any(k in cmd_str for k in ("compileall", "build", "compile")):
            return ExecutionResult(
                execution_id="bld-fail",
                status="failed",
                isolated=True,
                exit_code=1,
                stderr="compile failed",
                image=config.image,
            )
        if self.fail_tests and any(k in cmd_str for k in ("pytest", "unittest", "test")):
            return ExecutionResult(
                execution_id="tst-fail",
                status="failed",
                isolated=True,
                exit_code=1,
                stderr="test failed",
                image=config.image,
            )
        return ExecutionResult(
            execution_id="stage-ok",
            status="passed",
            isolated=True,
            exit_code=0,
            stdout="ok",
            duration_ms=100,
            image=config.image,
            network_enabled=config.allow_network,
        )


def _fastapi_files() -> dict[str, str]:
    return {
        "app/main.py": (
            "from fastapi import FastAPI\n"
            "app = FastAPI()\n"
            "@app.get('/health')\n"
            "def health():\n"
            "    return {'ok': True}\n"
        ),
        "requirements.txt": "fastapi\nuvicorn\npytest\n",
        "tests/test_api.py": "def test_ok(): assert True\n",
    }


def _flask_files() -> dict[str, str]:
    return {
        "app.py": (
            "from flask import Flask\n"
            "app = Flask(__name__)\n"
            "@app.route('/ping')\n"
            "def ping():\n"
            "    return 'pong'\n"
        ),
        "requirements.txt": "flask\n",
    }


def _express_files() -> dict[str, str]:
    return {
        "package.json": json.dumps({
            "name": "ex-api",
            "dependencies": {"express": "^4.18.0"},
            "scripts": {"start": "node server.js", "test": "node --test"},
        }),
        "server.js": (
            "const express = require('express');\n"
            "const app = express();\n"
            "app.get('/api/status', (req, res) => res.json({ ok: true }));\n"
            "app.listen(process.env.PORT || 3000);\n"
        ),
    }


def _spring_maven_files() -> dict[str, str]:
    return {
        "backend/pom.xml": (
            "<project><dependencies>"
            "<dependency><artifactId>spring-boot-starter-web</artifactId></dependency>"
            "<dependency><artifactId>spring-boot-starter-actuator</artifactId></dependency>"
            "</dependencies></project>"
        ),
        "backend/src/main/resources/application.properties": "server.port=8080\n",
        "backend/src/main/java/com/acme/DemoController.java": (
            "package com.acme;\n"
            "import org.springframework.web.bind.annotation.RestController;\n"
            "import org.springframework.web.bind.annotation.GetMapping;\n"
            "@RestController\n"
            "public class DemoController {\n"
            "  @GetMapping(\"/api/ping\")\n"
            "  public String ping() { return \"ok\"; }\n"
            "}\n"
        ),
    }


def _spring_gradle_files() -> dict[str, str]:
    return {
        "backend/build.gradle": "dependencies { implementation 'org.springframework.boot:spring-boot-starter-web' }\n",
        "backend/src/main/resources/application.properties": "server.port=8080\n",
        "backend/src/main/java/com/acme/DemoController.java": (
            "package com.acme;\n"
            "import org.springframework.web.bind.annotation.RestController;\n"
            "import org.springframework.web.bind.annotation.GetMapping;\n"
            "@RestController\n"
            "public class DemoController {\n"
            "  @GetMapping(\"/hello\")\n"
            "  public String hello() { return \"hi\"; }\n"
            "}\n"
        ),
    }


def test_probe_path_discovery_conservative() -> None:
    fa_paths = _discover_runtime_probe_paths(_fastapi_files(), "fastapi")
    assert fa_paths[0] == "/health"
    assert "/openapi.json" in fa_paths
    assert "/" in fa_paths

    fl_paths = _discover_runtime_probe_paths(_flask_files(), "flask")
    assert fl_paths[0] == "/ping"
    assert "/" in fl_paths

    ex_paths = _discover_runtime_probe_paths(_express_files(), "express")
    assert ex_paths[0] == "/api/status"

    sb_paths = _discover_runtime_probe_paths(_spring_maven_files(), "spring-boot")
    assert sb_paths[0] == "/actuator/health"
    assert "/api/ping" in sb_paths


@pytest.mark.asyncio
async def test_fastapi_and_flask_runtime_success_and_failure(tmp_path: Path) -> None:
    # FastAPI success -> FULLY VERIFIED
    ok_runner = _FakeRuntimeRunner(available=True)
    eng_ok = UniversalVerificationEngine(runner=ok_runner)
    rep_ok = await eng_ok.verify(
        user_id="u1", files=_fastapi_files(), project_name="fa", workspace_dir=tmp_path, allow_network=True
    )
    assert rep_ok["stages"]["runtime"] == STATUS_PASSED
    assert rep_ok["runtime_verified"] is True
    assert rep_ok["runtime_required"] is True
    assert rep_ok["fully_verified"] is True
    assert rep_ok["overall_status"] == "FULLY VERIFIED"
    assert rep_ok["verification_status"] == VERIFICATION_FULLY_VERIFIED
    rt = rep_ok["runtime_verification"]
    assert rt["status"] == STATUS_PASSED
    assert rt["stack"] == "fastapi"
    assert rt["startup_category"] == "asgi_uvicorn"
    assert rt["ready"] is True
    assert rt["http_status"] == 200
    assert rt["exit_code"] == 0
    assert rt["relevant_files"] == ["app/main.py"]
    assert "## Runtime Verification" in render_verification_report_markdown(rep_ok)

    # Flask startup crash (non-zero exit) -> FAILED + diagnosis populated
    crash_res = ExecutionResult(
        execution_id="fl-crash",
        status="failed",
        isolated=True,
        exit_code=1,
        stdout=_marker({
            "stack": "flask",
            "startup_category": "wsgi_flask",
            "ready": False,
            "http_status": None,
            "probe_path": None,
            "timed_out": False,
            "duration_ms": 180,
            "error": "Server exited early (code 1): ImportError: bad import sk-or-v1-secretkey1234567890",
        }),
        stderr="ImportError: bad import in app.py",
        duration_ms=200,
    )
    rep_fail = await UniversalVerificationEngine(runner=_FakeRuntimeRunner(runtime_result=crash_res)).verify(
        user_id="u1", files=_flask_files(), project_name="fl", workspace_dir=tmp_path, allow_network=True
    )
    assert rep_fail["stages"]["runtime"] == STATUS_FAILED
    assert rep_fail["runtime_verified"] is False
    assert rep_fail["overall_status"] == "FAILED"
    assert rep_fail["verification_status"] == VERIFICATION_FAILED
    assert rep_fail["runtime_verification"]["exit_code"] == 1
    assert "sk-or-v1-secretkey1234567890" not in (rep_fail["runtime_verification"]["error_summary"] or "")
    assert rep_fail["diagnosis"]["findings"]


@pytest.mark.asyncio
async def test_node_express_runtime_success_and_http_failure(tmp_path: Path) -> None:
    ok_res = ExecutionResult(
        execution_id="ex-ok",
        status="passed",
        isolated=True,
        exit_code=0,
        stdout=_marker({
            "stack": "express",
            "startup_category": "node_http",
            "ready": True,
            "http_status": 200,
            "probe_path": "/api/status",
            "timed_out": False,
            "duration_ms": 410,
            "error": None,
        }),
        duration_ms=420,
    )
    rep_ok = await UniversalVerificationEngine(runner=_FakeRuntimeRunner(runtime_result=ok_res)).verify(
        user_id="u1", files=_express_files(), project_name="ex", workspace_dir=tmp_path, allow_network=True
    )
    assert rep_ok["stages"]["runtime"] == STATUS_PASSED
    assert rep_ok["runtime_verified"] is True
    assert rep_ok["overall_status"] == "FULLY VERIFIED"
    assert rep_ok["runtime_verification"]["http_status"] == 200

    # Generic 404 on '/' must NOT pass runtime verification
    res_404 = ExecutionResult(
        execution_id="ex-404",
        status="failed",
        isolated=True,
        exit_code=1,
        stdout=_marker({
            "stack": "express",
            "startup_category": "node_http",
            "ready": True,
            "http_status": 404,
            "probe_path": "/",
            "timed_out": False,
            "duration_ms": 210,
            "error": "HTTP 404 on '/' (generic 404 does not verify application routes).",
        }),
        stderr="HTTP 404 on '/'",
    )
    rep_404 = await UniversalVerificationEngine(runner=_FakeRuntimeRunner(runtime_result=res_404)).verify(
        user_id="u1", files=_express_files(), project_name="ex404", workspace_dir=tmp_path, allow_network=True
    )
    assert rep_404["stages"]["runtime"] == STATUS_FAILED
    assert rep_404["runtime_verified"] is False
    assert rep_404["runtime_verification"]["http_status"] == 404
    assert "404" in (rep_404["runtime_verification"]["error_summary"] or "")

    # HTTP 500 failure
    res_500 = ExecutionResult(
        execution_id="ex-500",
        status="failed",
        isolated=True,
        exit_code=1,
        stdout=_marker({
            "stack": "express",
            "startup_category": "node_http",
            "ready": True,
            "http_status": 500,
            "probe_path": "/api/status",
            "timed_out": False,
            "duration_ms": 210,
            "error": "HTTP 500 on /api/status",
        }),
        stderr="HTTP 500 on /api/status",
    )
    rep_500 = await UniversalVerificationEngine(runner=_FakeRuntimeRunner(runtime_result=res_500)).verify(
        user_id="u1", files=_express_files(), project_name="ex500", workspace_dir=tmp_path, allow_network=True
    )
    assert rep_500["stages"]["runtime"] == STATUS_FAILED
    assert rep_500["runtime_verification"]["http_status"] == 500


@pytest.mark.asyncio
async def test_spring_boot_maven_and_gradle_runtime_success_and_timeout(tmp_path: Path) -> None:
    sb_ok = ExecutionResult(
        execution_id="sb-ok",
        status="passed",
        isolated=True,
        exit_code=0,
        stdout=_marker({
            "stack": "spring-boot",
            "startup_category": "spring_boot_maven",
            "ready": True,
            "http_status": 200,
            "probe_path": "/actuator/health",
            "timed_out": False,
            "duration_ms": 3400,
            "error": None,
        }),
        duration_ms=3500,
    )
    rep_ok = await UniversalVerificationEngine(runner=_FakeRuntimeRunner(runtime_result=sb_ok)).verify(
        user_id="u1", files=_spring_maven_files(), project_name="sb", workspace_dir=tmp_path, allow_network=True
    )
    assert rep_ok["stages"]["runtime"] == STATUS_PASSED
    assert rep_ok["runtime_verified"] is True
    assert rep_ok["overall_status"] == "FULLY VERIFIED"
    assert rep_ok["runtime_verification"]["startup_category"] == "spring_boot_maven"

    # Gradle readiness timeout -> FAILED with timed_out=True
    sb_to = ExecutionResult(
        execution_id="sb-to",
        status="timeout",
        isolated=True,
        exit_code=None,
        stdout=_marker({
            "stack": "spring-boot",
            "startup_category": "spring_boot_gradle",
            "ready": False,
            "http_status": None,
            "probe_path": None,
            "timed_out": True,
            "duration_ms": 110000,
            "error": "Readiness timed out",
        }),
        timed_out=True,
        error_message="Isolated execution exceeded timeout (120s) and was terminated.",
    )
    rep_to = await UniversalVerificationEngine(runner=_FakeRuntimeRunner(runtime_result=sb_to)).verify(
        user_id="u1", files=_spring_gradle_files(), project_name="sbg", workspace_dir=tmp_path, allow_network=True
    )
    assert rep_to["stages"]["runtime"] == STATUS_FAILED
    assert rep_to["overall_status"] == "FAILED"
    assert rep_to["runtime_verification"]["timed_out"] is True
    assert rep_to["runtime_verification"]["ready"] is False


@pytest.mark.asyncio
async def test_missing_offline_deps_and_docker_unavailable_are_honest(tmp_path: Path) -> None:
    # Missing offline deps (allow_network=False, no cache) -> NOT EXECUTED, never FAILED/FULLY VERIFIED
    runner_offline = _FakeRuntimeRunner(available=True)
    rep_off = await UniversalVerificationEngine(runner=runner_offline).verify(
        user_id="u1", files=_express_files(), project_name="ex-off", workspace_dir=tmp_path, allow_network=False
    )
    assert rep_off["stages"]["dependencies"] == STATUS_NOT_EXECUTED
    assert rep_off["stages"]["runtime"] == STATUS_NOT_EXECUTED
    assert rep_off["runtime_verified"] is False
    assert rep_off["fully_verified"] is False
    assert rep_off["verification_status"] == VERIFICATION_PARTIALLY_VERIFIED
    assert rep_off["overall_status"] == "PARTIALLY VERIFIED"
    assert rep_off["runtime_verification"]["status"] == STATUS_NOT_EXECUTED
    # No runtime container should have been launched without offline dependencies
    assert not any("node -e" in " ".join(c.command) for c in runner_offline.seen_configs)

    # Docker unavailable -> zero sandbox executions, no host fallback
    runner_nodocker = _FakeRuntimeRunner(available=False)
    rep_nd = await UniversalVerificationEngine(runner=runner_nodocker).verify(
        user_id="u1", files=_fastapi_files(), project_name="fa-nd", workspace_dir=tmp_path, allow_network=True
    )
    assert rep_nd["sandbox_available"] is False
    assert rep_nd["stages"]["runtime"] == STATUS_NOT_EXECUTED
    assert rep_nd["runtime_verified"] is False
    assert rep_nd["fully_verified"] is False
    assert rep_nd["verification_status"] == VERIFICATION_UNCOMPILED
    assert runner_nodocker.seen_configs == []


@pytest.mark.asyncio
async def test_security_invariants_preserved_for_all_runtime_configs(tmp_path: Path) -> None:
    real_runner = DockerSandboxRunner()
    for name, files in (
        ("fastapi", _fastapi_files()),
        ("express", _express_files()),
        ("spring-maven", _spring_maven_files()),
        ("spring-gradle", _spring_gradle_files()),
    ):
        fake = _FakeRuntimeRunner(available=True)
        await UniversalVerificationEngine(runner=fake).verify(
            user_id="u1", files=files, project_name=name, workspace_dir=tmp_path, allow_network=True
        )
        rt_cfgs = [
            c for c in fake.seen_configs
            if any(k in " ".join(c.command) for k in ("exec(base64", "eval(Buffer.from", "ascen-spring-runtime.log"))
        ]
        assert rt_cfgs, f"expected runtime config for {name}"
        for cfg in rt_cfgs:
            assert cfg.image in ALLOWED_CONTAINER_IMAGES
            assert cfg.allow_network is False
            assert cfg.read_only_root is True
            args = real_runner.build_docker_args(container_name="ascen-test", workspace_dir=tmp_path, config=cfg)
            assert "--cap-drop" in args and "ALL" in args
            assert "--security-opt" in args and "no-new-privileges" in args
            assert "--user" in args and "65534:65534" in args
            assert "--network" in args and "none" in args
            assert "--read-only" in args
            assert all("docker.sock" not in a.lower() for a in args)


@pytest.mark.asyncio
async def test_build_only_cli_project_and_build_verified_vs_fully_verified(tmp_path: Path) -> None:
    # Non-web CLI Go project: no HTTP check forced, build passes -> BUILD VERIFIED (never FULLY VERIFIED)
    go_cli = {
        "go.mod": "module example.com/cli\n\ngo 1.22\n",
        "main.go": "package main\nfunc main() {}\n",
    }
    rep_go = await UniversalVerificationEngine(runner=_FakeRuntimeRunner(available=True)).verify(
        user_id="u1", files=go_cli, project_name="gocli", workspace_dir=tmp_path, allow_network=True
    )
    assert rep_go["runtime_required"] is False
    assert rep_go["stages"]["runtime"] == STATUS_NOT_APPLICABLE
    assert rep_go["stages"]["build"] == STATUS_PASSED
    assert rep_go["build_verified"] is True
    assert rep_go["runtime_verified"] is False
    assert rep_go["fully_verified"] is False
    assert rep_go["overall_status"] == "BUILD VERIFIED"
    assert rep_go["verification_status"] == VERIFICATION_BUILD_VERIFIED

    # Honest completion status maps BUILD_VERIFIED -> completed_unverified
    honest = resolve_honest_completion_status(rep_go, has_bundle=True)
    assert honest["status"] == "completed_unverified"
    assert honest["fully_verified"] is False

    # Completion gate with require_full_verification=True rejects BUILD_VERIFIED
    blockers = evaluate_completion_gate(rep_go, require_full_verification=True)
    assert blockers
    assert any("BUILD_VERIFIED" in b for b in blockers)

    # Web/API project with build & tests passed but runtime NOT EXECUTED -> BUILD VERIFIED (never FULLY VERIFIED)
    build_only_report = {
        "overall_status": "BUILD VERIFIED",
        "verification_status": VERIFICATION_BUILD_VERIFIED,
        "passed": True,
        "runtime_required": True,
        "runtime_verified": False,
        "stages": {
            "generated": STATUS_PASSED,
            "static": STATUS_PASSED,
            "dependencies": STATUS_PASSED,
            "build": STATUS_PASSED,
            "tests": STATUS_PASSED,
            "runtime": STATUS_NOT_EXECUTED,
        },
        "checks": [],
    }
    assert evaluate_completion_gate(build_only_report, require_full_verification=True)
    assert resolve_honest_completion_status(build_only_report, has_bundle=True)["status"] == "completed_unverified"

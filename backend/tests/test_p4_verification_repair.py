from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agent.workspace_tools import WorkspaceOverlay, WorkspaceToolExecutor
from app.sandbox.docker_runner import ExecutionResult
from app.sandbox.startup_diagnoser import diagnose_verification_report
from app.sandbox.universal_verifier import (
    STATUS_FAILED,
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    UniversalVerificationEngine,
    render_verification_report_markdown,
)


class FakeSandboxRunner:
    """Isolated fake runner — never invokes host shell or live Docker."""

    def __init__(self, *, available: bool = True, results_by_stage: dict[str, ExecutionResult] | None = None):
        self.available = available
        self.results_by_stage = results_by_stage or {}
        self.configs_seen: list = []

    def detect_availability(self):
        return (
            {"available": True, "reason": "ok"}
            if self.available
            else {"available": False, "reason": "Docker daemon unavailable (mocked)"}
        )

    async def execute_in_sandbox(self, *, user_id, workspace_dir, config):
        self.configs_seen.append(config)
        cmd = " ".join(config.command)
        if "pip install" in cmd or "npm install" in cmd:
            return self.results_by_stage.get(
                "dependencies", ExecutionResult(execution_id="exec-dep", status="passed", exit_code=0, isolated=True, stdout="deps ok")
            )
        if "pytest" in cmd or "unittest" in cmd or "npm test" in cmd or "go test" in cmd:
            return self.results_by_stage.get(
                "tests", ExecutionResult(execution_id="exec-tst", status="passed", exit_code=0, isolated=True, stdout="tests ok")
            )
        if "compileall" in cmd or "run build" in cmd or "test-compile" in cmd or "go build" in cmd:
            return self.results_by_stage.get(
                "build", ExecutionResult(execution_id="exec-bld", status="passed", exit_code=0, isolated=True, stdout="build ok")
            )
        return self.results_by_stage.get(
            "runtime", ExecutionResult(execution_id="exec-run", status="passed", exit_code=0, isolated=True, stdout="runtime ok")
        )


@pytest.mark.asyncio
async def test_p4_multistack_detection_and_network_disabled_by_default(tmp_path: Path):
    stacks = {
        "python": {
            "app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
            "requirements.txt": "fastapi\npytest\n",
            "tests/test_ok.py": "def test_one(): assert True\n",
        },
        "react_node": {
            "package.json": '{"name":"fe","dependencies":{"react":"^18.0.0"},"scripts":{"build":"vite build","test":"vitest run"}}',
            "src/App.jsx": "export default function App() { return null; }\n",
        },
        "spring_boot": {
            "pom.xml": "<project><dependencies><dependency><artifactId>spring-boot-starter-web</artifactId></dependency></dependencies></project>",
            "src/main/java/AppController.java": "import org.springframework.web.bind.annotation.RestController;\n@RestController class AppController {}\n",
            "src/main/resources/application.properties": "server.port=8080\n",
        },
        "go": {
            "go.mod": "module example.com/demo\n\ngo 1.22\n",
            "main.go": "package main\nfunc main() {}\n",
            "main_test.go": "package main\nimport \"testing\"\nfunc TestX(t *testing.T) {}\n",
        },
    }

    for name, files in stacks.items():
        runner = FakeSandboxRunner(available=True)
        engine = UniversalVerificationEngine(runner=runner)
        rep = await engine.verify(
            user_id="u1", files=files, project_name=name, workspace_dir=tmp_path, allow_network=False
        )
        # Network MUST stay disabled by default for every executed sandbox command
        assert all(not cfg.allow_network for cfg in runner.configs_seen), f"Network leaked in {name}"
        assert "stage_summary" in rep
        assert "diagnosis" in rep
        assert rep["stages"]["static"] == STATUS_PASSED
        if name == "python":
            assert rep["stages"]["build"] == STATUS_PASSED
        else:
            # With allow_network=False and no pre-installed deps/caches, deps & build are honestly NOT EXECUTED
            assert rep["stages"]["dependencies"] == STATUS_NOT_EXECUTED
            assert rep["stages"]["build"] == STATUS_NOT_EXECUTED
            assert any("network access is disabled" in r.lower() for r in rep["not_executed_reasons"])


@pytest.mark.asyncio
async def test_p4_build_passed_never_claims_runtime_verified(tmp_path: Path):
    files = {
        "go.mod": "module example.com/svc\n\ngo 1.22\n",
        "main.go": "package main\nfunc main() {}\n",
    }
    engine = UniversalVerificationEngine(runner=FakeSandboxRunner(available=True))
    rep = await engine.verify(
        user_id="u1", files=files, project_name="gosvc", workspace_dir=tmp_path, allow_network=True
    )
    assert rep["stages"]["build"] == STATUS_PASSED
    assert rep["runtime_verified"] is False
    assert "runtime startup not verified" in rep["label"].lower()


@pytest.mark.asyncio
async def test_p4_syntax_dependency_config_and_test_diagnosis(tmp_path: Path):
    engine = UniversalVerificationEngine(runner=FakeSandboxRunner(available=True))

    # 1. Python syntax error -> exact file + line + auto_repairable
    syn_rep = await engine.verify(
        user_id="u1",
        files={"app/calc.py": "def add(a, b\n    return a + b\n"},
        project_name="syn",
        workspace_dir=None,
    )
    assert syn_rep["overall_status"] == "FAILED"
    diag_syn = syn_rep["diagnosis"]
    assert diag_syn["primary_category"] == "syntax_error"
    assert diag_syn["can_auto_repair"] is True
    assert "app/calc.py" in diag_syn["targeted_files"]

    # 2. Invalid package.json -> configuration_error
    cfg_rep = await engine.verify(
        user_id="u1",
        files={"package.json": "{bad json", "src/index.js": "export const x = 1;\n"},
        project_name="cfg",
        workspace_dir=None,
    )
    assert cfg_rep["diagnosis"]["primary_category"] == "configuration_error"
    assert "package.json" in cfg_rep["diagnosis"]["targeted_files"]

    # 3. Unresolved JS relative import -> dependency_error
    imp_rep = await engine.verify(
        user_id="u1",
        files={
            "package.json": '{"name":"app","dependencies":{"react":"18.0.0"}}',
            "src/App.jsx": "import Missing from './Missing.jsx';\nexport default function App(){return Missing;}\n",
        },
        project_name="imp",
        workspace_dir=None,
    )
    assert imp_rep["diagnosis"]["primary_category"] == "dependency_error"
    assert "src/App.jsx" in imp_rep["diagnosis"]["targeted_files"]

    # 4. Failing pytest inside Docker -> test_failure + exit_code + affected file
    fail_runner = FakeSandboxRunner(
        available=True,
        results_by_stage={
            "tests": ExecutionResult(
                execution_id="exec-tst-fail",
                status="failed",
                exit_code=1,
                isolated=True,
                stderr="FAILED tests/test_math.py:12 - AssertionError: assert 3 == 4",
            )
        },
    )
    # 4a. With allow_network=False (default), tests are honestly skipped when deps aren't installed
    test_eng = UniversalVerificationEngine(runner=fail_runner)
    skipped_rep = await test_eng.verify(
        user_id="u1",
        files={
            "app/math_util.py": "def add(a, b): return a + b\n",
            "tests/test_math.py": "def test_add(): assert 1 + 2 == 4\n",
        },
        project_name="tst",
        workspace_dir=tmp_path,
        allow_network=False,
    )
    assert skipped_rep["stages"]["tests"] == STATUS_NOT_EXECUTED

    # 4b. With approved deps (mock runner only, no real network), failing pytest -> test_failure + exit_code + affected file
    test_rep = await test_eng.verify(
        user_id="u1",
        files={
            "app/math_util.py": "def add(a, b): return a + b\n",
            "tests/test_math.py": "def test_add(): assert 1 + 2 == 4\n",
        },
        project_name="tst",
        workspace_dir=tmp_path,
        allow_network=True,
    )
    assert test_rep["stages"]["tests"] == STATUS_FAILED
    assert test_rep["diagnosis"]["primary_category"] == "test_failure"
    assert "tests/test_math.py" in test_rep["diagnosis"]["targeted_files"]
    assert test_rep["diagnosis"]["findings"][0]["exit_code"] == 1

    md = render_verification_report_markdown(test_rep)
    assert "## Root-Cause Diagnosis" in md
    assert "test_failure" in md


def test_p4_security_finding_and_missing_dep_are_not_auto_repaired():
    diag = diagnose_verification_report(
        failed_checks=[
            {
                "name": "security_scan",
                "detail": "Hardcoded key sk-proj-1234567890abcdefghijklmnop in .env",
                "required": True,
            }
        ],
        execution_logs=[
            {
                "stage": "runtime",
                "status": "failed",
                "exit_code": 1,
                "stderr": "ModuleNotFoundError: No module named 'pandas'",
            }
        ],
    )
    assert diag["primary_category"] == "security_finding"
    assert diag["can_auto_repair"] is False
    # Secret and .env path MUST NOT leak into diagnosis
    joined = str(diag)
    assert "sk-proj-1234567890" not in joined
    assert all(".env" not in p for p in diag["targeted_files"])


@pytest.mark.asyncio
async def test_p4_docker_unavailable_never_executes_on_host(tmp_path: Path):
    runner = FakeSandboxRunner(available=False)
    engine = UniversalVerificationEngine(runner=runner)
    rep = await engine.verify(
        user_id="u1",
        files={
            "app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
            "requirements.txt": "fastapi\n",
        },
        project_name="nodocker",
        workspace_dir=tmp_path,
    )
    assert rep["sandbox_available"] is False
    assert rep["runtime_verified"] is False
    assert rep["stages"]["build"] == STATUS_NOT_EXECUTED
    assert rep["overall_status"] == "PARTIALLY VERIFIED"
    assert len(runner.configs_seen) == 0


@pytest.mark.asyncio
async def test_p4_staged_verify_repair_and_history_tracking():
    overlay = WorkspaceOverlay(base_files={"app/main.py": "def broken(:\n    return 1\n"})
    ws = SimpleNamespace(id="ws-p4", user_id="u-1", name="demo-p4")
    tool = WorkspaceToolExecutor(ws, overlay, user_id="u-1")

    # 1. Initial verify catches syntax error and records history
    v1 = await tool.execute("verify_staged", {})
    assert v1["ok"] is True
    assert v1["overall_status"] == "FAILED"
    assert v1["diagnosis"]["primary_category"] == "syntax_error"
    assert "app/main.py" in v1["diagnosis"]["targeted_files"]
    assert len(overlay.verification_history) == 1

    # 2. Targeted surgical repair via replace_in_file (no full rewrite needed)
    patch = await tool.execute(
        "replace_in_file",
        {
            "path": "app/main.py",
            "old_text": "def broken(:",
            "new_text": "def broken():",
            "summary": "Fix missing closing parenthesis",
        },
    )
    assert patch["ok"] is True
    assert patch["staged"] is True

    # 3. Re-verify passes and preserves full verification history
    v2 = await tool.execute("verify_staged", {})
    assert v2["passed"] is True
    assert v2["stages"]["static"] == STATUS_PASSED
    assert v2["diagnosis"]["primary_category"] == "none"
    assert len(overlay.verification_history) == 2
    assert overlay.verification_history[0]["overall_status"] == "FAILED"
    assert overlay.verification_history[1]["passed"] is True


def test_p4_stall_fingerprint_is_stable_for_repeated_failure():
    f1 = diagnose_verification_report(
        failed_checks=[{"name": "python_syntax", "detail": "SyntaxError in app/a.py line 3", "required": True}],
        execution_logs=[],
    )
    f2 = diagnose_verification_report(
        failed_checks=[{"name": "python_syntax", "detail": "SyntaxError in app/a.py line 3", "required": True}],
        execution_logs=[],
    )
    f3 = diagnose_verification_report(
        failed_checks=[{"name": "python_syntax", "detail": "SyntaxError in app/b.py line 9", "required": True}],
        execution_logs=[],
    )
    assert f1["fingerprint"] and f1["fingerprint"] == f2["fingerprint"]
    assert f1["fingerprint"] != f3["fingerprint"]


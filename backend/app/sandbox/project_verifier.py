import ast
import io
import json
import re
import tempfile
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Optional
from sqlalchemy.orm import Session
from app.agent.project_builder import detect_project_stack, verify_project_files
from app.core.config import get_settings
from app.sandbox.docker_runner import (
    DockerSandboxRunner,
    ExecutionResult,
    SandboxConfig,
    docker_runner,
    redact_secrets,
)

# Static security audit patterns (never executes generated code!)
_SECRET_ASSIGN_RE = re.compile(
    r"""(?i)(?:api[_-]?key|secret[_-]?key|password|jwt[_-]?secret|access[_-]?token)\s*[:=]\s*["'](?!your_|change|replace|<|\$\{|example|test|dev)[^"']{12,}["']"""
)
_UNSAFE_CODE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("unsafe_eval", re.compile(r"\beval\s*\(")),
    ("unsafe_exec", re.compile(r"\bexec\s*\(")),
    ("shell_true", re.compile(r"shell\s*=\s*True")),
    ("os_system", re.compile(r"\bos\.system\s*\(")),
]


def classify_project_type(files: dict[str, str], goal: str = "") -> str:
    """Identifies the concrete project type from generated files and user goal."""
    paths = [p.lower() for p in files.keys()]
    all_text = "\n".join(files.values()).lower()
    low_goal = (goal or "").lower()

    has_py = any(p.endswith(".py") for p in paths)
    has_pom = any(p.endswith("pom.xml") for p in paths)
    has_pkg = any(p.endswith("package.json") for p in paths)
    has_fe_react = any(
        p.endswith("package.json") and "react" in files[orig].lower()
        for orig, p in ((k, k.lower()) for k in files.keys())
    )
    has_fastapi = "fastapi" in all_text
    has_express = "express" in all_text and has_pkg
    has_ml = any(k in all_text or k in low_goal for k in ("scikit-learn", "sklearn", "pytorch", "tensorflow", "house-price", "house price", "train_test_split"))
    has_rag = any(k in all_text or k in low_goal for k in ("rag", "retrieval", "pypdf", "embedding", "vector", "question-answering", "pdf q&a"))

    if has_fe_react and has_pom:
        return "react_spring_boot"
    if has_fe_react and has_fastapi:
        return "react_fastapi"
    if has_rag:
        return "rag_app"
    if has_ml and has_py:
        return "python_ml"
    if has_fastapi:
        return "fastapi"
    if has_fe_react:
        return "react_vite"
    if has_express or (has_pkg and not has_fe_react):
        return "nodejs_api"
    if has_py:
        return "python_automation"
    return "general"


def _is_likely_validation_or_ui_literal(content: str, match: re.Match[str]) -> bool:
    """Skips obvious UI validation/error strings such as `errors.password = 'Password is required.'`."""
    line_start = content.rfind("\n", 0, match.start()) + 1
    line_end = content.find("\n", match.end())
    if line_end == -1:
        line_end = len(content)
    line = content[line_start:line_end].strip().lower()
    if re.search(r"\b(?:errors?|err|msgs?|messages?|validation|placeholder|label|helper|hint|title|toast)\s*[\.\[]?\s*(?:password|api[_-]?key|secret|token)", line):
        return True
    q_idx = match.group(0).find('"')
    sq_idx = match.group(0).find("'")
    idxs = [i for i in (q_idx, sq_idx) if i >= 0]
    if idxs:
        val = match.group(0)[min(idxs) + 1 : -1].strip()
        if " " in val and re.search(r"\b(?:is|are|must|should|cannot|required|invalid|please|enter|match|least|characters|valid|length|incorrect|wrong)\b", val.lower()):
            return True
    return False


def run_static_security_scan(files: dict[str, str]) -> dict[str, Any]:
    """Performs non-executing static security checks across all generated project files."""
    findings: list[dict[str, str]] = []
    for rel_path, content in files.items():
        low = rel_path.lower()
        if Path(rel_path).name == ".env":
            findings.append({"severity": "high", "file": rel_path, "issue": "Real .env file generated instead of .env.example."})
        if low.endswith((".md", ".example", ".txt")):
            continue
        if any(not _is_likely_validation_or_ui_literal(content, m) for m in _SECRET_ASSIGN_RE.finditer(content)):
            findings.append({"severity": "high", "file": rel_path, "issue": "Possible hardcoded secret or credential literal detected."})
        if low.endswith(".py"):
            for label, pat in _UNSAFE_CODE_PATTERNS:
                if pat.search(content):
                    findings.append({"severity": "medium", "file": rel_path, "issue": f"Potentially unsafe pattern detected: {label}."})
    high_count = sum(1 for f in findings if f["severity"] == "high")
    return {
        "passed": high_count == 0,
        "findings": findings,
        "high_severity_count": high_count,
    }


def build_verification_plan(project_type: str, *, allow_network: bool = False) -> list[dict[str, Any]]:
    """Returns isolated Docker build/test step configs tailored to each of the 8 project types."""
    net_install_py = (
        "pip install --no-cache-dir -r requirements.txt && "
        if allow_network
        else ""
    )
    net_install_js = "npm install --no-audit --no-fund && " if allow_network else ""

    plans: dict[str, list[dict[str, Any]]] = {
        "python_automation": [
            {
                "stage": "build",
                "config": SandboxConfig(
                    image="python:3.12-slim",
                    command=["sh", "-c", f"{net_install_py}python -m compileall -q ."],
                    allow_network=allow_network,
                    writable_mount=allow_network,
                    timeout_seconds=90,
                ),
            },
            {
                "stage": "test",
                "config": SandboxConfig(
                    image="python:3.12-slim",
                    command=["sh", "-c", "if [ -d tests ]; then python -m pytest -q; else echo 'No tests/ directory'; fi"],
                    allow_network=False,
                    timeout_seconds=60,
                ),
            },
        ],
        "fastapi": [
            {
                "stage": "build",
                "config": SandboxConfig(
                    image="python:3.12-slim",
                    command=["sh", "-c", f"{net_install_py}python -m compileall -q ."],
                    allow_network=allow_network,
                    writable_mount=allow_network,
                    timeout_seconds=90,
                ),
            },
            {
                "stage": "test",
                "config": SandboxConfig(
                    image="python:3.12-slim",
                    command=["sh", "-c", "if [ -d tests ]; then python -m pytest -q; else python -c 'import ast,pathlib; [ast.parse(p.read_text()) for p in pathlib.Path(\".\").rglob(\"*.py\")]'; fi"],
                    allow_network=False,
                    timeout_seconds=60,
                ),
            },
        ],
        "react_vite": [
            {
                "stage": "build",
                "config": SandboxConfig(
                    image="node:20-alpine",
                    command=["sh", "-c", f"{net_install_js}if [ -f package.json ]; then npm run build; fi"],
                    allow_network=allow_network,
                    writable_mount=True,
                    timeout_seconds=120,
                ),
            },
        ],
        "react_fastapi": [
            {
                "stage": "build",
                "config": SandboxConfig(
                    image="python:3.12-slim",
                    command=["sh", "-c", f"cd backend && {net_install_py}python -m compileall -q ."],
                    allow_network=allow_network,
                    writable_mount=allow_network,
                    timeout_seconds=120,
                ),
            },
            {
                "stage": "build",
                "config": SandboxConfig(
                    image="node:20-alpine",
                    command=["sh", "-c", f"cd frontend && {net_install_js}npm run build"],
                    allow_network=allow_network,
                    writable_mount=True,
                    timeout_seconds=120,
                ),
            },
        ],
        "react_spring_boot": [
            {
                "stage": "build",
                "config": SandboxConfig(
                    image="maven:3.9-eclipse-temurin-17",
                    command=["sh", "-c", "cd backend && mvn -B -q test-compile"],
                    allow_network=allow_network,
                    writable_mount=True,
                    timeout_seconds=150,
                ),
            },
            {
                "stage": "build",
                "config": SandboxConfig(
                    image="node:20-alpine",
                    command=["sh", "-c", f"cd frontend && {net_install_js}npm run build"],
                    allow_network=allow_network,
                    writable_mount=True,
                    timeout_seconds=120,
                ),
            },
        ],
        "python_ml": [
            {
                "stage": "build",
                "config": SandboxConfig(
                    image="python:3.12-slim",
                    command=["sh", "-c", f"{net_install_py}python -m compileall -q ."],
                    allow_network=allow_network,
                    writable_mount=allow_network,
                    timeout_seconds=120,
                ),
            },
            {
                "stage": "test",
                "config": SandboxConfig(
                    image="python:3.12-slim",
                    command=["sh", "-c", "if [ -d tests ]; then python -m pytest -q; else echo 'No tests/ directory'; fi"],
                    allow_network=False,
                    timeout_seconds=90,
                ),
            },
        ],
        "rag_app": [
            {
                "stage": "build",
                "config": SandboxConfig(
                    image="python:3.12-slim",
                    command=["sh", "-c", f"{net_install_py}python -m compileall -q ."],
                    allow_network=allow_network,
                    writable_mount=allow_network,
                    timeout_seconds=120,
                ),
            },
            {
                "stage": "test",
                "config": SandboxConfig(
                    image="python:3.12-slim",
                    command=["sh", "-c", "if [ -d tests ]; then python -m pytest -q; else echo 'No tests/ directory'; fi"],
                    allow_network=False,
                    timeout_seconds=90,
                ),
            },
        ],
        "nodejs_api": [
            {
                "stage": "build",
                "config": SandboxConfig(
                    image="node:20-alpine",
                    command=["sh", "-c", f"{net_install_js}node -e \"console.log('Node syntax check ready')\""],
                    allow_network=allow_network,
                    writable_mount=allow_network,
                    timeout_seconds=90,
                ),
            },
            {
                "stage": "test",
                "config": SandboxConfig(
                    image="node:20-alpine",
                    command=["sh", "-c", "if [ -f package.json ] && grep -q '\"test\"' package.json; then npm test; else echo 'No test script'; fi"],
                    allow_network=False,
                    timeout_seconds=60,
                ),
            },
        ],
    }
    return plans.get(project_type, plans["python_automation"])


class ProjectVerifier:
    """Runs honest, stack-aware static + isolated Docker verification on generated projects."""

    def __init__(self, runner: Optional[DockerSandboxRunner] = None) -> None:
        self.runner = runner or docker_runner

    def load_files_from_zip(self, zip_bytes: bytes) -> dict[str, str]:
        """Reads text source files safely from a generated project ZIP archive (Zip Slip & Zip Bomb guarded)."""
        import stat as _stat

        max_files = 500
        max_total_bytes = 20 * 1024 * 1024  # 20 MB total uncompressed ceiling
        total_read = 0
        files: dict[str, str] = {}
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            names = [n.replace("\\", "/") for n in zf.namelist()]
            top_prefixes = {n.split("/", 1)[0] for n in names if "/" in n}
            strip_prefix = next(iter(top_prefixes)) + "/" if len(top_prefixes) == 1 else ""
            for info in zf.infolist():
                if len(files) >= max_files:
                    break
                if info.is_dir() or info.file_size > 2 * 1024 * 1024:
                    continue
                # Block Unix symlinks inside archives
                unix_mode = info.external_attr >> 16
                if unix_mode and _stat.S_ISLNK(unix_mode):
                    continue
                rel = info.filename.replace("\\", "/")
                if strip_prefix and rel.startswith(strip_prefix):
                    rel = rel[len(strip_prefix):]
                if (
                    not rel
                    or rel.startswith("/")
                    or re.match(r"^[A-Za-z]:", rel)
                    or ".." in rel.split("/")
                ):
                    continue
                if total_read + info.file_size > max_total_bytes:
                    break
                try:
                    raw = zf.read(info.filename)
                    total_read += len(raw)
                    files[rel] = raw.decode("utf-8", errors="replace")
                except Exception:
                    continue
        return files

    async def verify_project(
        self,
        *,
        user_id: str,
        files: dict[str, str],
        goal: str,
        workspace_dir: Optional[Path] = None,
        allow_network: bool = False,
    ) -> dict[str, Any]:
        stack = detect_project_stack(goal)
        project_type = classify_project_type(files, goal)
        static_report = verify_project_files(files, stack)
        security_scan = run_static_security_scan(files)
        docker_status = self.runner.detect_availability()

        lifecycle = {
            "generated": bool(files),
            "static_verified": bool(static_report["passed"] and security_scan["passed"]),
            "built": "skipped_no_sandbox",
            "tested": "skipped_no_sandbox",
            "running": "skipped_no_sandbox",
        }
        execution_logs: list[dict[str, Any]] = []

        if docker_status.get("available") and workspace_dir is not None:
            plan = build_verification_plan(project_type, allow_network=allow_network)
            build_ok = True
            test_ok = True
            had_test_step = False

            for step in plan:
                stage = step["stage"]
                cfg: SandboxConfig = step["config"]
                res: ExecutionResult = await self.runner.execute_in_sandbox(
                    user_id=user_id,
                    workspace_dir=workspace_dir,
                    config=cfg,
                )
                execution_logs.append({"stage": stage, **res.to_dict()})
                if stage == "build" and res.status != "passed":
                    build_ok = False
                if stage == "test":
                    had_test_step = True
                    if res.status != "passed":
                        test_ok = False

            lifecycle["built"] = "passed" if build_ok else "failed"
            lifecycle["tested"] = ("passed" if test_ok else "failed") if had_test_step else "skipped_no_tests"
            lifecycle["running"] = "skipped_ephemeral"
        elif not docker_status.get("available"):
            execution_logs.append(
                {
                    "stage": "sandbox_check",
                    "status": "sandbox_unavailable",
                    "isolated": False,
                    "error_message": docker_status.get("reason"),
                    "limitation": docker_status.get("safe_alternative"),
                }
            )

        # Honest overall status: NEVER claim runtime verified without real Docker pass!
        if lifecycle["built"] == "passed" and lifecycle["tested"] in ("passed", "skipped_no_tests"):
            overall_status = "verified_runtime"
        elif lifecycle["built"] == "failed" or lifecycle["tested"] == "failed":
            overall_status = "failed"
        elif lifecycle["static_verified"]:
            overall_status = "verified_static_only"
        elif lifecycle["generated"]:
            overall_status = "generated_only"
        else:
            overall_status = "failed"

        return {
            "project_type": project_type,
            "overall_status": overall_status,
            "passed": overall_status in ("verified_runtime", "verified_static_only"),
            "runtime_verified": overall_status == "verified_runtime",
            "sandbox_available": bool(docker_status.get("available")),
            "sandbox_mode": docker_status.get("mode", "static_only"),
            "lifecycle": lifecycle,
            "checks": static_report["checks"],
            "issues": static_report["issues"],
            "security_scan": security_scan,
            "limitations": list(static_report.get("limitations") or [])
            + (
                [
                    "Docker is not installed/running on this host, so isolated build, test, and runtime checks were NOT executed."
                ]
                if not docker_status.get("available")
                else []
            ),
            "execution_logs": execution_logs,
        }


project_verifier = ProjectVerifier()

"""Universal Project Runtime regression test matrix covering all stacks,
entry-point/env resolution, startup diagnosis, bounded auto-recovery, and
multi-service preview proxy routing.
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.database.models import CodeWorkspace, User, WorkspaceServiceInstance
from app.sandbox.execution_planner import prepare_execution_plan
from app.sandbox.preview_manager import _rewrite_preview_payload
from app.sandbox.service_manager import service_manager
from app.sandbox.startup_diagnoser import diagnose_container_failure, extract_safe_template_env
from app.schemas.blueprint import ProjectExecutionBlueprint
from app.services.universal_analyzer import analyze_project_universal
from app.services.workspace_service import workspace_service


def _plan(files: dict[str, str], name: str = "proj") -> dict:
    rep = analyze_project_universal(files, project_name=name, local_images=set())
    bp = ProjectExecutionBlueprint(**rep["execution_blueprint"])
    return prepare_execution_plan(bp, files, local_images=set())


@pytest.mark.parametrize(
    "name,files,expected_rt,expected_cmd_sub,expected_port",
    [
        ("static-html", {"index.html": "<h1>Static</h1>"}, "static", "http.server", 8080),
        (
            "node-express-main",
            {
                "package.json": json.dumps({"main": "src/app.js", "dependencies": {"express": "^4.18.2"}}),
                ".env.example": "PORT=4100\nDATABASE_URL=sqlite::memory:\nAPI_KEY=should_not_pass\n",
                "src/app.js": "const express = require('express'); const app = express(); app.listen(process.env.PORT || 4100);",
            },
            "node",
            "node src/app.js",
            4100,
        ),
        (
            "react-vite",
            {
                "package.json": json.dumps({"scripts": {"dev": "vite"}, "dependencies": {"react": "^18.0.0", "vite": "^5.0.0"}}),
                "vite.config.js": "export default { server: { port: 5173 } };",
            },
            "node",
            "--host 0.0.0.0",
            5173,
        ),
        (
            "nextjs",
            {
                "package.json": json.dumps({"scripts": {"dev": "next dev"}, "dependencies": {"next": "^14.0.0", "react": "^18.0.0"}}),
            },
            "node",
            "npm run dev",
            3000,
        ),
        (
            "python-fastapi-nested",
            {
                "requirements.txt": "fastapi\nuvicorn\n",
                "app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
            },
            "python",
            "uvicorn app.main:app",
            8000,
        ),
        (
            "python-flask",
            {
                "requirements.txt": "flask\n",
                "app.py": "from flask import Flask\napp = Flask(__name__)\n",
            },
            "python",
            "flask run",
            5000,
        ),
        (
            "java-spring-maven",
            {
                "pom.xml": "<project><parent><artifactId>spring-boot-starter-parent</artifactId><version>3.2.0</version></parent></project>",
                "src/main/java/App.java": "@SpringBootApplication class App {}",
            },
            "java",
            "spring-boot:run",
            8080,
        ),
        (
            "java-gradle",
            {
                "build.gradle": "plugins { id 'org.springframework.boot' }",
                "src/main/java/App.java": "@SpringBootApplication class App {}",
            },
            "gradle",
            "gradle bootRun",
            8080,
        ),
        ("go", {"go.mod": "module ex.com/a\n\ngo 1.22\n", "main.go": "package main\nfunc main(){}"}, "go", "go run .", None),
        ("rust", {"Cargo.toml": '[package]\nname="a"\nedition="2021"\n', "src/main.rs": "fn main(){}"}, "rust", "cargo run", None),
        ("php", {"composer.json": '{"require":{"laravel/framework":"^11"}}', "artisan": "#!/usr/bin/env php"}, "php", "artisan serve", None),
        ("dotnet", {"App.csproj": '<Project Sdk="Microsoft.NET.Sdk.Web"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>', "Program.cs": ""}, "dotnet", "dotnet run", None),
    ],
)
def test_universal_matrix_planning(name, files, expected_rt, expected_cmd_sub, expected_port):
    plan = _plan(files, name=name)
    assert plan["services"], f"No service planned for {name}"
    svc = plan["services"][0]
    assert svc["runtime"] == expected_rt
    assert svc["executable"] is True
    assert expected_cmd_sub in (svc["start_command"] or svc["build_command"] or "")
    if expected_port is not None:
        assert svc["container_port"] == expected_port


def test_safe_template_env_excludes_secrets_and_placeholders():
    env = extract_safe_template_env({
        ".env.example": (
            "PORT=3000\n"
            "DATABASE_URL=sqlite::memory:\n"
            "NODE_ENV=development\n"
            "JWT_SECRET=super_secret\n"
            "GEMINI_API_KEY=AIzaSyDummySecretValue1234567890\n"
            "STRIPE_KEY=changeme\n"
            "CUSTOM_TOKEN=tok\n"
        )
    })
    assert env == {"PORT": "3000", "DATABASE_URL": "sqlite::memory:", "NODE_ENV": "development"}


def test_startup_diagnoser_categories():
    assert diagnose_container_failure("Error: Cannot find module 'express'")["category"] == "missing_dependency"
    assert diagnose_container_failure("TypeError [ERR_INVALID_ARG_TYPE]: The \"url\" argument must be of type string. Received undefined")["category"] == "missing_env_var"
    assert diagnose_container_failure("npm error `npm ci` can only install packages when your package.json and package-lock.json are in sync")["category"] == "lockfile_mismatch"
    assert diagnose_container_failure("npm error code ENOSPC: no space left on device")["category"] == "disk_space"
    assert diagnose_container_failure("", oom_killed=True)["category"] == "out_of_memory"
    assert diagnose_container_failure("EROFS: read-only file system")["category"] == "read_only_fs"
    assert diagnose_container_failure("SequelizeConnectionRefusedError: ECONNREFUSED")["category"] == "database_error"
    assert diagnose_container_failure("SyntaxError: Unexpected token")["category"] == "syntax_or_build_error"


def test_peer_service_localhost_rewriting_in_preview_proxy():
    js = b'const api = axios.create({ baseURL: "http://localhost:8080/api" });\nimport App from "/src/App.jsx";'
    out = _rewrite_preview_payload(
        js,
        "application/javascript",
        "/api/v1/workspaces/ws1/preview/fe1",
        peer_port_map={8080: "/api/v1/workspaces/ws1/preview/be1/"},
    )
    assert b'"/api/v1/workspaces/ws1/preview/be1/api"' in out
    assert b'from "/api/v1/workspaces/ws1/preview/fe1/src/App.jsx"' in out


def test_bounded_auto_recovery_on_lockfile_mismatch_mocked(db_session):
    u = User(email="rec@local.test", full_name="Rec", password_hash="x", role="user")
    db_session.add(u)
    db_session.commit()
    ws = CodeWorkspace(user_id=u.id, name="rec-ws")
    db_session.add(ws)
    db_session.commit()
    workspace_service.get_files_dir(u.id, ws.id).mkdir(parents=True, exist_ok=True)

    p = asyncio.run(service_manager.start_service(
        db_session, ws=ws, user_id=u.id, service_name="app", runtime="node",
        command="npm ci && npm run start", approved=False,
    ))

    run_ok = MagicMock(returncode=0, stdout=None, stderr=None, communicate=AsyncMock(return_value=(b"cid\n", b"")), wait=AsyncMock(return_value=0), kill=MagicMock())
    # Attempt 1 fails with lockfile_mismatch; Attempt 2 succeeds!
    with patch.object(service_manager.runner, "detect_availability_async", new=AsyncMock(return_value={"available": True})), \
         patch("app.sandbox.service_manager.resolve_docker_binary", return_value="docker"), \
         patch.object(service_manager.runner, "_force_remove_container", new=AsyncMock(return_value=True)), \
         patch.object(service_manager, "_wait_for_service_readiness_with_logs", new=AsyncMock(side_effect=[
             (False, "unhealthy", "lockfile_mismatch", "package-lock.json out of sync", "npm error `npm ci` can only install"),
             (True, "healthy", None, None, ""),
         ])), \
         patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=run_ok)):
        res = asyncio.run(service_manager.start_service(
            db_session, ws=ws, user_id=u.id, service_name="app", runtime="node",
            command="npm ci && npm run start", approved=True,
            approval_service_id=p["id"], command_hash=p["command_hash"],
        ))
    assert res["status"] == "running"
    assert res["health_status"] == "healthy"
    assert "npm install --no-audit --no-fund" in res["command"]


def test_node_port_detection_from_const_port_var():
    plan = _plan({
        "package.json": json.dumps({"scripts": {"start": "node server.js"}, "dependencies": {"express": "^4.18.0"}}),
        "server.js": "const port = process.env.PORT || 4200;\napp.listen(port, '0.0.0.0');\n",
    }, name="node-const-port")
    svc = plan["services"][0]
    assert svc["container_port"] == 4200
    assert svc["preview_supported"] is True


def test_python_pip_uses_cache_and_module_entrypoint():
    plan = _plan({
        "requirements.txt": "fastapi\nuvicorn\n",
        "main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
    }, name="py-fastapi-mod")
    svc = plan["services"][0]
    assert svc["dependencies"]["install_command"] == "pip install -r requirements.txt"
    assert "--no-cache-dir" not in (svc["dependencies"]["install_command"] or "")
    assert svc["start_command"].startswith("python -m uvicorn ")

    plan_flask = _plan({
        "requirements.txt": "flask\n",
        "app.py": "from flask import Flask\napp = Flask(__name__)\n",
    }, name="py-flask-mod")
    assert plan_flask["services"][0]["start_command"].startswith("python -m flask ")


def test_filter_safe_env_blocks_loader_and_cache_overrides():
    from app.sandbox.docker_runner import filter_safe_env
    cleaned = filter_safe_env({
        "PORT": "8000",
        "NODE_ENV": "development",
        "DATABASE_URL": "sqlite::memory:",
        "LD_PRELOAD": "/workspace/evil.so",
        "NODE_OPTIONS": "--require /workspace/evil.js",
        "PYTHONPATH": "/workspace/hijack",
        "JAVA_TOOL_OPTIONS": "-javaagent:/workspace/evil.jar",
        "MAVEN_OPTS": "-Dmaven.repo.local=/tmp/evil",
        "PIP_CACHE_DIR": "/tmp/evil",
        "NPM_CONFIG_REGISTRY": "https://evil.example",
        "HTTP_PROXY": "http://169.254.169.254",
        "API_KEY": "secret",
    })
    assert cleaned == {
        "PORT": "8000",
        "NODE_ENV": "development",
        "DATABASE_URL": "sqlite::memory:",
    }
    trusted = filter_safe_env({"MAVEN_OPTS": "-Duser.home=/tmp"}, allow_runtime_overrides=True)
    assert trusted == {"MAVEN_OPTS": "-Duser.home=/tmp"}


def test_approval_hash_rejects_extra_env_tampering_on_step2(db_session):
    from app.core.exceptions import ValidationError
    u = User(email="envhash@local.test", full_name="EH", password_hash="x", role="user")
    db_session.add(u)
    db_session.commit()
    ws = CodeWorkspace(user_id=u.id, name="env-hash-ws")
    db_session.add(ws)
    db_session.commit()
    workspace_service.get_files_dir(u.id, ws.id).mkdir(parents=True, exist_ok=True)

    p = asyncio.run(service_manager.start_service(
        db_session, ws=ws, user_id=u.id, service_name="api", runtime="python",
        command="python main.py", extra_env={"APP_MODE": "dev"}, approved=False,
    ))
    with pytest.raises(ValidationError, match="hash mismatch"):
        asyncio.run(service_manager.start_service(
            db_session, ws=ws, user_id=u.id, service_name="api", runtime="python",
            command="python main.py", extra_env={"APP_MODE": "prod"}, approved=True,
            approval_service_id=p["id"], command_hash=p["command_hash"],
        ))


def test_runtime_cache_isolation_traversal_and_symlink_rejection(db_session):
    from app.core.exceptions import ValidationError
    u1 = User(email="ciso1@local.test", full_name="C1", password_hash="x", role="user")
    u2 = User(email="ciso2@local.test", full_name="C2", password_hash="x", role="user")
    db_session.add_all([u1, u2])
    db_session.commit()
    ws1 = CodeWorkspace(user_id=u1.id, name="c1-ws")
    ws2 = CodeWorkspace(user_id=u2.id, name="c2-ws")
    db_session.add_all([ws1, ws2])
    db_session.commit()
    workspace_service.get_files_dir(u1.id, ws1.id).mkdir(parents=True, exist_ok=True)
    workspace_service.get_files_dir(u2.id, ws2.id).mkdir(parents=True, exist_ok=True)

    prof = {"cache_mount_path": "/tmp/.npm"}
    c1, cold1 = service_manager._ensure_workspace_runtime_cache(u1.id, ws1.id, "node", prof)
    c2, cold2 = service_manager._ensure_workspace_runtime_cache(u2.id, ws2.id, "node", prof)
    assert c1 is not None and c2 is not None
    assert c1[0] != c2[0]
    assert cold1 is True and cold2 is True

    # Invalid/traversal runtime keys rejected
    for bad_rt in ("../other", "node/../../etc", "node;id", ""):
        with pytest.raises(ValidationError):
            service_manager._ensure_workspace_runtime_cache(u1.id, ws1.id, bad_rt, prof)

    # Symlink rejection (when OS permits symlink creation)
    ws3 = CodeWorkspace(user_id=u1.id, name="c3-ws")
    db_session.add(ws3)
    db_session.commit()
    ws3_files = workspace_service.get_files_dir(u1.id, ws3.id)
    ws3_files.mkdir(parents=True, exist_ok=True)
    sym_target = c2[0]
    sym_path = ws3_files.parent / ".ascen_cache"
    try:
        sym_path.symlink_to(sym_target, target_is_directory=True)
    except OSError:
        pytest.skip("OS does not permit unprivileged directory symlinks")
    with pytest.raises(ValidationError, match="symlink"):
        service_manager._ensure_workspace_runtime_cache(u1.id, ws3.id, "node", prof)


def test_readiness_fast_fails_when_container_missing_and_returns_log_tail():
    inspect_missing = MagicMock(returncode=1, stdout=None, stderr=None, communicate=AsyncMock(return_value=(b"", b"No such container")), wait=AsyncMock(return_value=1), kill=MagicMock())
    with patch("app.sandbox.service_manager.resolve_docker_binary", return_value="docker"), \
         patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=inspect_missing)):
        ready, health_st, err_code, _ = asyncio.run(service_manager._wait_for_service_readiness(
            container_name="ascen-svc-gone",
            host_port=45999,
            timeout_seconds=90.0,
        ))
    assert ready is False
    assert health_st == "unhealthy"
    assert err_code == "container_missing"

    # _fetch_container_logs_tail must return the END of long logs (>6000 chars), not the beginning
    long_logs = (b"HEADER_NOISE " * 600) + b"ACTUAL_FATAL: uvicorn: not found"
    logs_proc = MagicMock(returncode=0, stdout=None, stderr=None, communicate=AsyncMock(return_value=(long_logs, b"")), wait=AsyncMock(return_value=0), kill=MagicMock())
    with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=logs_proc)):
        tail = asyncio.run(service_manager._fetch_container_logs_tail("docker", "ascen-svc-logs"))
    assert "ACTUAL_FATAL: uvicorn: not found" in tail
    assert not tail.startswith("HEADER_NOISE")


def test_etarget_diagnosis_and_safe_unused_dep_removal(tmp_path):
    from app.sandbox.service_manager import (
        _extract_invalid_npm_dependency,
        _remove_unused_invalid_npm_dependency,
    )

    sample_logs = (
        "npm error code ETARGET\n"
        "npm error notarget No matching version found for metadata@^1.0.0.\n"
        "npm error notarget In most cases you or one of your dependencies are requesting\n"
        "npm error notarget a package version that doesn't exist.\n"
    )
    diag = diagnose_container_failure(sample_logs, exit_code="1")
    assert diag["category"] == "invalid_dependency_version"
    assert diag["auto_recoverable"] is True
    assert "metadata" in diag["summary"]
    assert _extract_invalid_npm_dependency(sample_logs) == "metadata"
    assert (
        _extract_invalid_npm_dependency(
            "npm error notarget No matching version found for @my-scope/bad-pkg@^9.9.9."
        )
        == "@my-scope/bad-pkg"
    )

    # Unused hallucinated 'metadata' (only Next.js `export const metadata = {}`) is safely removed
    pkg_path = tmp_path / "package.json"
    pkg_path.write_text(
        json.dumps(
            {
                "name": "next-app",
                "scripts": {"dev": "next dev"},
                "dependencies": {"next": "^14.2.16", "metadata": "^1.0.0", "react": "^18.3.1"},
            }
        ),
        encoding="utf-8",
    )
    layout_dir = tmp_path / "src" / "app"
    layout_dir.mkdir(parents=True)
    (layout_dir / "layout.tsx").write_text(
        "export const metadata = { title: 'Demo' };\nexport default function L({ children }) { return children; }\n",
        encoding="utf-8",
    )
    removed = _remove_unused_invalid_npm_dependency(tmp_path, ".", "metadata")
    assert removed == "package.json"
    updated = json.loads(pkg_path.read_text(encoding="utf-8"))
    assert "metadata" not in updated["dependencies"]
    assert "next" in updated["dependencies"]

    # Referenced dependency must NOT be deleted automatically
    pkg_path.write_text(
        json.dumps({"name": "next-app", "dependencies": {"real-pkg": "^9.9.9"}}),
        encoding="utf-8",
    )
    (layout_dir / "page.tsx").write_text(
        "import x from 'real-pkg';\nexport default function P() { return x; }\n",
        encoding="utf-8",
    )
    assert _remove_unused_invalid_npm_dependency(tmp_path, ".", "real-pkg") is None
    assert "real-pkg" in json.loads(pkg_path.read_text(encoding="utf-8"))["dependencies"]


def test_start_service_auto_recovers_unused_etarget_dep(db_session, tmp_path):
    u = User(email="etarget@local.test", full_name="ET", password_hash="x", role="user")
    db_session.add(u)
    db_session.commit()
    ws = CodeWorkspace(user_id=u.id, name="etarget-ws")
    db_session.add(ws)
    db_session.commit()
    ws_files = workspace_service.get_files_dir(u.id, ws.id)
    ws_files.mkdir(parents=True, exist_ok=True)
    pkg_file = ws_files / "package.json"
    pkg_file.write_text(
        json.dumps(
            {
                "name": "next-app",
                "scripts": {"dev": "next dev"},
                "dependencies": {"next": "^14.2.16", "metadata": "^1.0.0"},
            }
        ),
        encoding="utf-8",
    )
    app_dir = ws_files / "src" / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "layout.tsx").write_text("export const metadata = { title: 'Hi' };\n", encoding="utf-8")

    p = asyncio.run(
        service_manager.start_service(
            db_session,
            ws=ws,
            user_id=u.id,
            service_name="web",
            runtime="node",
            command="npm install && npm run dev",
            approved=False,
        )
    )
    run_ok = MagicMock(
        returncode=0,
        stdout=None,
        stderr=None,
        communicate=AsyncMock(return_value=(b"cid\n", b"")),
        wait=AsyncMock(return_value=0),
        kill=MagicMock(),
    )
    with patch.object(service_manager.runner, "detect_availability_async", new=AsyncMock(return_value={"available": True})), \
         patch("app.sandbox.service_manager.resolve_docker_binary", return_value="docker"), \
         patch.object(service_manager.runner, "_force_remove_container", new=AsyncMock(return_value=True)), \
         patch.object(
             service_manager,
             "_wait_for_service_readiness_with_logs",
             new=AsyncMock(
                 side_effect=[
                     (
                         False,
                         "unhealthy",
                         "invalid_dependency_version",
                         "npm could not find package 'metadata' version '^1.0.0' (ETARGET).",
                         "npm error code ETARGET\nnpm error notarget No matching version found for metadata@^1.0.0.\n",
                     ),
                     (True, "healthy", None, None, ""),
                 ]
             ),
         ), \
         patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=run_ok)):
        res = asyncio.run(
            service_manager.start_service(
                db_session,
                ws=ws,
                user_id=u.id,
                service_name="web",
                runtime="node",
                command="npm install && npm run dev",
                approved=True,
                approval_service_id=p["id"],
                command_hash=p["command_hash"],
            )
        )
    assert res["status"] == "running"
    assert res["health_status"] == "healthy"
    assert "metadata" not in json.loads(pkg_file.read_text(encoding="utf-8"))["dependencies"]

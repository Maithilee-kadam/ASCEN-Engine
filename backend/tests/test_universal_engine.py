"""Comprehensive tests for the Universal Project Understanding, Repair,
Runtime Registry, Verification, and Service Lifecycle Engine.
"""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.agent.workspace_tools import WorkspaceOverlay, WorkspaceToolExecutor
from app.core.exceptions import ValidationError
from app.database.models import CodeWorkspace, RuntimePullApproval, User, WorkspaceServiceInstance
from app.sandbox.docker_runner import DockerSandboxRunner, SandboxConfig, docker_runner
from app.sandbox.runtime_registry import (
    ALLOWED_CONTAINER_IMAGES,
    get_runtime_spec,
    is_allowlisted_image,
    list_runtime_registry,
)
from app.sandbox.service_manager import service_manager
from app.sandbox.universal_verifier import UniversalVerificationEngine, detect_project_profile
from app.services.universal_analyzer import analyze_project_universal


def test_universal_detection_python_fastapi():
    files = {
        "requirements.txt": "fastapi==0.115.0\npytest==8.3.0\n",
        "pyproject.toml": '[project]\nrequires-python = ">=3.11"\n',
        "app/main.py": 'import os\nfrom fastapi import FastAPI\napp = FastAPI()\n@app.get("/health")\ndef h():\n    return {"env": os.getenv("APP_ENV")}\n',
        "tests/test_main.py": "def test_ok(): assert True\n",
        ".env.example": "APP_ENV=dev\nUNUSED_VAR=1\n",
    }
    report = analyze_project_universal(files, project_name="py-api", local_images={"python:3.12-slim"})
    assert "python" in report["profile"]["languages"]
    assert "fastapi" in report["profile"]["backend_frameworks"]
    assert "pytest" in report["profile"]["test_frameworks"]
    assert report["runtime_versions"]["python"] == ">=3.11"
    assert any(ep["path"] == "app/main.py" for ep in report["entry_points"])
    assert "UNUSED_VAR" in report["environment_variables"]["unwired_example_keys"]
    assert report["required_runtimes"][0]["image_status"] == "present"
    cmds = [c["command"] for s in report["services"] for c in s["commands"]]
    assert "python -m pytest -q" in cmds


def test_universal_detection_java_spring_diagnostics():
    files = {
        "README.md": "Run ./mvnw spring-boot:run",
        "backend/pom.xml": (
            "<project><parent><artifactId>spring-boot-starter-parent</artifactId><version>3.2.0</version></parent>"
            "<properties><java.version>17</java.version></properties></project>"
        ),
        "backend/.env.example": "SERVER_PORT=8080\nDB_URL=jdbc:h2:mem:test\n",
        "backend/src/main/resources/application.properties": "spring.datasource.url=jdbc:h2:mem:test\n",
        "backend/src/main/java/com/ex/CorsConfig.java": (
            'public class CorsConfig { void f() { r.addMapping("/api/**").allowedOrigins("http://localhost:5173"); } }'
        ),
        "backend/src/main/java/com/ex/ItemController.java": (
            '@RestController @RequestMapping("/api/items") public class ItemController { @GetMapping public String get() { return ""; } }'
        ),
        "frontend/package.json": json.dumps({
            "scripts": {"dev": "vite", "build": "vite build"},
            "dependencies": {"react": "^18.2.0", "vite": "^5.0.0", "axios": "^1.6.0"},
        }),
        "frontend/vite.config.js": "export default { server: { port: 3000 } };",
        "frontend/src/api.js": "export const getOther = () => axios.get('/api/missing-resource');",
    }
    report = analyze_project_universal(files, project_name="spring-react-test", local_images=set())
    codes = {d["code"] for d in report["diagnostics"]}
    assert report["is_monorepo"] is True
    assert "missing_entry_point" in codes
    assert "cors_port_mismatch" in codes
    assert "missing_lockfile" in codes
    assert "missing_maven_wrapper" in codes
    assert "unmatched_frontend_api" in codes
    assert "unwired_env_example" in codes
    assert report["runtime_versions"]["java"] == "17"
    assert report["runtime_versions"]["spring-boot"] == "3.2.0"
    assert all(rt["image_status"] == "missing" for rt in report["required_runtimes"] if rt["image"])


def test_universal_detection_multistack_ecosystems():
    files = {
        "web/package.json": json.dumps({"dependencies": {"@angular/core": "^17.0.0"}}),
        "web/angular.json": "{}",
        "web/tsconfig.json": "{}",
        "vueapp/package.json": json.dumps({"dependencies": {"vue": "^3.4.0"}}),
        "vueapp/vue.config.js": "module.exports = {};",
        "svc-go/go.mod": "module example.com/svc\n\ngo 1.22\n",
        "svc-go/main.go": "package main\nfunc main() {}\n",
        "svc-rs/Cargo.toml": '[package]\nname = "svc"\nedition = "2021"\n',
        "svc-rs/src/main.rs": "fn main() {}\n",
        "phpapp/composer.json": '{"require":{}}',
        "phpapp/artisan": "#!/usr/bin/env php",
        "dotnetapp/App.csproj": "<Project><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>",
        "dotnetapp/Program.cs": "Console.WriteLine();",
        "rbapp/Gemfile": "gem 'rails'",
        "flapp/pubspec.yaml": "name: app\nenvironment:\n  sdk: '>=3.2.0 <4.0.0'\ndependencies:\n  flutter:\n    sdk: flutter\n",
        "flapp/lib/main.dart": "void main() {}",
        "nb/bad.ipynb": '{"not_cells": true}',
    }
    report = analyze_project_universal(files, project_name="polyglot", local_images=set())
    langs = set(report["profile"]["languages"])
    assert {"typescript", "go", "rust", "php", "csharp", "ruby", "dart", "python"}.issubset(langs)
    assert "angular" in report["profile"]["frontend_frameworks"]
    assert "vue" in report["profile"]["frontend_frameworks"]
    assert "laravel" in report["profile"]["backend_frameworks"]
    assert "flutter" in report["profile"]["frontend_frameworks"]
    assert any(d["code"] == "invalid_notebook" for d in report["diagnostics"])
    assert report["runtime_versions"]["go"] == "1.22"
    assert report["runtime_versions"]["rust_edition"] == "2021"
    assert report["runtime_versions"]["dotnet"] == "net8.0"


def test_invalid_configs_reported():
    files = {
        "package.json": "{not valid json",
        "pom.xml": "<project><broken>",
        "bad.ipynb": "{broken",
    }
    report = analyze_project_universal(files, project_name="broken", local_images=set())
    codes = {d["code"] for d in report["diagnostics"]}
    assert {"invalid_json", "invalid_xml"}.issubset(codes)


def test_runtime_registry_and_env_security(tmp_path: Path):
    assert is_allowlisted_image("python:3.12-slim") is True
    assert is_allowlisted_image("node:20-alpine") is True
    assert is_allowlisted_image("maven:3.9-eclipse-temurin-17") is True
    assert is_allowlisted_image("evil/untrusted:latest") is False

    flutter_spec = get_runtime_spec("flutter")
    assert flutter_spec.image is None
    assert flutter_spec.support_status == "partially_supported"

    runner = DockerSandboxRunner()
    args = runner.build_docker_args(
        container_name="ascen-test-sec",
        workspace_dir=tmp_path,
        config=SandboxConfig(
            image="maven:3.9-eclipse-temurin-17",
            command=["mvn", "-version"],
            tmpfs_size="256m",
            extra_env={
                "MAVEN_CONFIG": "/tmp/.m2",
                "GEMINI_API_KEY": "MUST_BE_DROPPED",
                "JWT_SECRET": "MUST_BE_DROPPED",
                "DB_PASSWORD": "MUST_BE_DROPPED",
            },
        ),
    )
    joined = " ".join(args)
    assert "MAVEN_CONFIG=/tmp/.m2" in joined
    assert "MUST_BE_DROPPED" not in joined
    assert "--cap-drop ALL" in joined
    assert "no-new-privileges" in joined
    assert "--user 65534:65534" in joined
    assert "--read-only" in joined
    assert "--network none" in joined
    assert "size=256m" in joined

    with pytest.raises(ValidationError):
        asyncio.run(runner.pull_allowlisted_image("untrusted/malicious:1.0"))


def test_shell_injection_subdir_quoted_in_verifier():
    files = {
        "evil;id/package.json": json.dumps({"scripts": {"build": "echo hi"}, "dependencies": {"react": "^18.0.0"}}),
        "evil;id/src/index.js": "export const x = 1;",
    }
    engine = UniversalVerificationEngine()
    profile = detect_project_profile(files, "inj")
    for ad in engine.registry.matching(profile, files):
        for st in ad.build_stages(profile, files):
            cmd = " ".join(st.config.command)
            assert "'evil;id'" in cmd


def test_workspace_tool_analyze_project_universal(db_session):
    u = User(email="univtool@local.test", full_name="Univ", password_hash="x", role="user")
    db_session.add(u)
    db_session.commit()
    ws = CodeWorkspace(user_id=u.id, name="go-sample")
    db_session.add(ws)
    db_session.commit()
    overlay = WorkspaceOverlay(base_files={"go.mod": "module m\n\ngo 1.22\n", "main.go": "package main\nfunc main(){}\n"})
    ex = WorkspaceToolExecutor(ws, overlay, user_id=u.id)
    res = asyncio.run(ex.execute("analyze_project_universal", {}))
    assert res["ok"] is True
    assert "go" in res["profile"]["languages"]


def test_universal_apis_approvals_and_isolation(client, db_session, tmp_path: Path):
    reg_a = client.post(
        "/api/v1/auth/register",
        json={"email": "owner-univ@example.com", "full_name": "Owner", "password": "StrongPassword123!"},
    )
    assert reg_a.status_code == 201, reg_a.text
    auth_headers = {"Authorization": f"Bearer {reg_a.json()['access_token']}"}
    # Create workspace via zip/folder upload endpoint for user A
    import io, zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("package.json", json.dumps({"name": "demo", "scripts": {"build": "echo ok", "start": "node index.js"}, "dependencies": {"express": "^4.18.0"}}))
        zf.writestr("index.js", "console.log('hi');\n")
    buf.seek(0)
    up = client.post(
        "/api/v1/workspaces/upload-zip",
        files={"file": ("demo.zip", buf.getvalue(), "application/zip")},
        headers=auth_headers,
    )
    assert up.status_code == 201, up.text
    ws_id = up.json()["id"]

    # Analyze endpoint
    an = client.get(f"/api/v1/workspaces/{ws_id}/universal/analyze", headers=auth_headers)
    assert an.status_code == 200
    assert "node" in [r["id"] for r in an.json()["required_runtimes"]]

    # Runtimes registry endpoint
    rt = client.get(f"/api/v1/workspaces/{ws_id}/runtimes", headers=auth_headers)
    assert rt.status_code == 200
    assert len(rt.json()["runtimes"]) >= 10

    # H2: Verify rejects single-request allow_network=True (no client boolean bypass!)
    vr_req = client.post(
        f"/api/v1/workspaces/{ws_id}/verify",
        json={"allow_network": True, "approved": False},
        headers=auth_headers,
    )
    assert vr_req.status_code == 200
    assert vr_req.json()["status"] == "awaiting_approval"
    # Passing approved=True without approval_id/hash fails
    vr_no_id = client.post(
        f"/api/v1/workspaces/{ws_id}/verify",
        json={"allow_network": True, "approved": True},
        headers=auth_headers,
    )
    assert vr_no_id.status_code == 400
    # Passing mismatched hash fails
    vr_bad = client.post(
        f"/api/v1/workspaces/{ws_id}/verify",
        json={"allow_network": True, "approved": True, "approval_id": vr_req.json()["id"], "request_hash": "badhash"},
        headers=auth_headers,
    )
    assert vr_bad.status_code == 400
    # Valid two-step approval succeeds once, then replay is rejected
    with patch.object(docker_runner, "detect_availability", return_value={"available": False, "reason": "Docker off"}):
        vr_ok = client.post(
            f"/api/v1/workspaces/{ws_id}/verify",
            json={
                "allow_network": True,
                "approved": True,
                "approval_id": vr_req.json()["id"],
                "request_hash": vr_req.json()["request_hash"],
            },
            headers=auth_headers,
        )
        assert vr_ok.status_code == 200
        assert vr_ok.json()["status"] == "verified"
    vr_replay = client.post(
        f"/api/v1/workspaces/{ws_id}/verify",
        json={
            "allow_network": True,
            "approved": True,
            "approval_id": vr_req.json()["id"],
            "request_hash": vr_req.json()["request_hash"],
        },
        headers=auth_headers,
    )
    assert vr_replay.status_code == 400

    # Untrusted image pull rejected immediately
    bad_pull = client.post(
        f"/api/v1/workspaces/{ws_id}/runtimes/pull",
        json={"image": "evil/rogue:latest", "approved": False},
        headers=auth_headers,
    )
    assert bad_pull.status_code == 400

    # Allowlisted image pull requires two-step server-verified approval
    p1 = client.post(
        f"/api/v1/workspaces/{ws_id}/runtimes/pull",
        json={"image": "node:20-alpine", "approved": False},
        headers=auth_headers,
    )
    assert p1.status_code == 200
    assert p1.json()["status"] == "awaiting_approval"
    # Reject mismatched hash
    bad_hash = client.post(
        f"/api/v1/workspaces/{ws_id}/runtimes/pull",
        json={"image": "node:20-alpine", "approved": True, "approval_id": p1.json()["id"], "request_hash": "deadbeef"},
        headers=auth_headers,
    )
    assert bad_hash.status_code == 400
    # Valid approval succeeds (mocked pull so test never downloads externally)
    with patch.object(docker_runner, "pull_allowlisted_image", new=AsyncMock(return_value={"status": "pulled", "image": "node:20-alpine", "exit_code": 0})):
        ok_pull = client.post(
            f"/api/v1/workspaces/{ws_id}/runtimes/pull",
            json={
                "image": "node:20-alpine",
                "approved": True,
                "approval_id": p1.json()["id"],
                "request_hash": p1.json()["request_hash"],
            },
            headers=auth_headers,
        )
        assert ok_pull.status_code == 200
        assert ok_pull.json()["status"] == "pulled"
    # Replay rejected
    replay_pull = client.post(
        f"/api/v1/workspaces/{ws_id}/runtimes/pull",
        json={
            "image": "node:20-alpine",
            "approved": True,
            "approval_id": p1.json()["id"],
            "request_hash": p1.json()["request_hash"],
        },
        headers=auth_headers,
    )
    assert replay_pull.status_code == 400

    # H1: Loopback preview WITHOUT allow_outbound_network is REJECTED (never silently enables outbound!)
    s_deny = client.post(
        f"/api/v1/workspaces/{ws_id}/services/start",
        json={
            "service_name": "api",
            "runtime": "node",
            "command": "node index.js",
            "container_port": 3000,
            "allow_inter_service_network": True,
            "allow_outbound_network": False,
            "allow_loopback_preview": True,
            "approved": False,
        },
        headers=auth_headers,
    )
    assert s_deny.status_code == 400

    # Service start approval flow + Docker unavailable honest response
    s1 = client.post(
        f"/api/v1/workspaces/{ws_id}/services/start",
        json={
            "service_name": "api",
            "runtime": "node",
            "command": "node index.js",
            "container_port": 3000,
            "allow_inter_service_network": True,
            "allow_outbound_network": True,
            "allow_loopback_preview": True,
            "approved": False,
        },
        headers=auth_headers,
    )
    assert s1.status_code == 200
    assert s1.json()["status"] == "awaiting_approval"
    # Tampered command rejected
    s_bad = client.post(
        f"/api/v1/workspaces/{ws_id}/services/start",
        json={
            "service_name": "api",
            "runtime": "node",
            "command": "node other.js",
            "container_port": 3000,
            "allow_inter_service_network": True,
            "allow_outbound_network": True,
            "allow_loopback_preview": True,
            "approved": True,
            "approval_service_id": s1.json()["id"],
            "command_hash": s1.json()["command_hash"],
        },
        headers=auth_headers,
    )
    assert s_bad.status_code == 400
    # Valid approval with Docker unavailable returns honest sandbox_unavailable
    with patch.object(service_manager.runner, "detect_availability", return_value={"available": False, "reason": "Docker off"}):
        s_ok = client.post(
            f"/api/v1/workspaces/{ws_id}/services/start",
            json={
                "service_name": "api",
                "runtime": "node",
                "command": "node index.js",
                "container_port": 3000,
                "allow_inter_service_network": True,
                "allow_outbound_network": True,
                "allow_loopback_preview": True,
                "approved": True,
                "approval_service_id": s1.json()["id"],
                "command_hash": s1.json()["command_hash"],
            },
            headers=auth_headers,
        )
        assert s_ok.status_code == 200
        assert s_ok.json()["status"] == "sandbox_unavailable"

    # Loopback-only binding & hardening checks on service_manager args builder
    svc_args = service_manager._build_service_docker_args(
        container_name="ascen-svc-test",
        workspace_id=ws_id,
        user_id="u1",
        service_id="s1",
        service_name="api",
        workspace_dir=tmp_path,
        subdir=".",
        image="node:20-alpine",
        profile={"shell": ["sh", "-c"], "cache_env": {"npm_config_cache": "/tmp/.npm", "API_KEY": "DROP_ME"}, "tmpfs_size": "128m"},
        command="node index.js",
        allow_inter_service_network=True,
        allow_outbound_network=True,
        allow_loopback_preview=True,
        network_name="ascen-ext-abc123",
        host_port=45123,
        container_port=3000,
        cpu_limit="1.0",
        memory_limit="512m",
        pids_limit=64,
        tmpfs_size="128m",
    )
    svc_joined = " ".join(svc_args)
    assert "-p 127.0.0.1:45123:3000" in svc_joined
    assert "0.0.0.0" not in svc_joined
    assert "DROP_ME" not in svc_joined
    assert "ascen.managed=true" in svc_joined
    assert "--network-alias api" in svc_joined
    assert "--user 65534:65534" in svc_joined
    assert "--read-only" in svc_joined
    assert "--cap-drop ALL" in svc_joined
    assert "no-new-privileges" in svc_joined
    assert "docker.sock" not in svc_joined.lower()

    # Cross-user isolation check
    reg_b = client.post("/api/v1/auth/register", json={"email": "other-univ@example.com", "full_name": "Other", "password": "StrongPassword123!"})
    assert reg_b.status_code == 201
    tok_b = reg_b.json()["access_token"]
    hdr_b = {"Authorization": f"Bearer {tok_b}"}
    assert client.get(f"/api/v1/workspaces/{ws_id}/universal/analyze", headers=hdr_b).status_code == 404
    assert client.get(f"/api/v1/workspaces/{ws_id}/services", headers=hdr_b).status_code == 404
    assert client.get(f"/api/v1/workspaces/{ws_id}/runtimes", headers=hdr_b).status_code == 404
    assert client.get(f"/api/v1/workspaces/{ws_id}/universal/analyze").status_code == 401


def test_verifier_adapters_cache_env_and_multimodule():
    files = {
        "svc-go/go.mod": "module m\n\ngo 1.22\n",
        "svc-go/main.go": "package main\nfunc main(){}\n",
        "svc-rs/Cargo.toml": '[package]\nname="r"\nedition="2021"\n',
        "svc-rs/src/main.rs": "fn main(){}\n",
        "native/CMakeLists.txt": "cmake_minimum_required(VERSION 3.16)\n",
        "native/main.cpp": "int main(){return 0;}\n",
        "web/package.json": json.dumps({"scripts": {"build": "vite build", "test": "vitest run"}, "dependencies": {"vue": "^3.4.0"}}),
        "web/pnpm-lock.yaml": "lockfileVersion: '6.0'\n",
        "web/tsconfig.json": '{"compilerOptions":{"strict":true}}\n',
        "mod-a/pom.xml": "<project/>",
        "mod-b/pom.xml": "<project/>",
    }
    engine = UniversalVerificationEngine()
    profile = detect_project_profile(files, "multi")
    adapters = {a.name: a for a in engine.registry.matching(profile, files)}

    go_st = adapters["go"].build_stages(profile, files)[0]
    assert go_st.config.extra_env.get("GOCACHE") == "/tmp/.go-cache"
    assert go_st.config.writable_mount is True
    assert "cd svc-go && go build ./..." in " ".join(go_st.config.command)

    rs_st = adapters["rust"].build_stages(profile, files)[0]
    assert rs_st.config.extra_env.get("CARGO_HOME") == "/tmp/.cargo"
    assert rs_st.config.writable_mount is True
    assert "cd svc-rs && cargo check --offline" in " ".join(rs_st.config.command)

    cpp_st = adapters["c_cpp"].build_stages(profile, files)[0]
    assert "cmake -B build" in " ".join(cpp_st.config.command)
    assert cpp_st.config.writable_mount is True

    js_bld = adapters["javascript"].build_stages(profile, files)[0]
    assert "pnpm run build" in " ".join(js_bld.config.command)
    js_tst = adapters["javascript"].test_stages(profile, files)[0]
    assert "pnpm run test" in " ".join(js_tst.config.command)
    assert js_tst.config.writable_mount is True

    js_checks = {c["name"]: c for c in adapters["javascript"].static_checks(files, profile)}
    assert js_checks["typescript_config"]["passed"] is True
    assert "vue_config" in js_checks

    java_builds = adapters["java"].build_stages(profile, files)
    assert len(java_builds) == 2


def test_h3_m1_m3_service_manager_hardening(tmp_path: Path):
    from app.sandbox.docker_runner import filter_safe_env, minimal_docker_env
    from app.sandbox.service_manager import compute_service_hash, workspace_network_name

    # M1: shared env filter drops all sensitive patterns and blocks untrusted runtime overrides
    env_sample = {
        "MAVEN_CONFIG": "/tmp/.m2",
        "PORT": "8080",
        "API_KEY": "bad",
        "MY_SECRET": "bad",
        "AUTH_TOKEN": "bad",
        "DB_PASS": "bad",
        "SESSION_COOKIE": "bad",
        "JWT_VAL": "bad",
    }
    assert filter_safe_env(env_sample) == {"PORT": "8080"}
    assert filter_safe_env(env_sample, allow_runtime_overrides=True) == {
        "MAVEN_CONFIG": "/tmp/.m2",
        "PORT": "8080",
    }
    min_env = minimal_docker_env()
    assert "PATH" in min_env
    assert "GEMINI_API_KEY" not in min_env

    # L1: collision-resistant network names differ across workspaces & outbound modes
    assert workspace_network_name("ws-1", outbound=False) != workspace_network_name("ws-2", outbound=False)
    assert workspace_network_name("ws-1", outbound=False) != workspace_network_name("ws-1", outbound=True)
    assert workspace_network_name("ws-1", outbound=False).startswith("ascen-int-")
    assert workspace_network_name("ws-1", outbound=True).startswith("ascen-ext-")

    # M2: changing user_id, image, or outbound flag invalidates hash
    base_h = compute_service_hash(
        user_id="u1", workspace_id="w1", service_name="s", subdir=".", runtime="node",
        image="node:20-alpine", command="node a.js", container_port=3000,
        allow_inter_service_network=True, allow_outbound_network=False, allow_loopback_preview=False,
        cpu_limit="1.0", memory_limit="512m", pids_limit=64, tmpfs_size="128m",
    )
    assert base_h != compute_service_hash(
        user_id="u2", workspace_id="w1", service_name="s", subdir=".", runtime="node",
        image="node:20-alpine", command="node a.js", container_port=3000,
        allow_inter_service_network=True, allow_outbound_network=False, allow_loopback_preview=False,
        cpu_limit="1.0", memory_limit="512m", pids_limit=64, tmpfs_size="128m",
    )
    assert base_h != compute_service_hash(
        user_id="u1", workspace_id="w1", service_name="s", subdir=".", runtime="node",
        image="python:3.12-slim", command="node a.js", container_port=3000,
        allow_inter_service_network=True, allow_outbound_network=False, allow_loopback_preview=False,
        cpu_limit="1.0", memory_limit="512m", pids_limit=64, tmpfs_size="128m",
    )
    assert base_h != compute_service_hash(
        user_id="u1", workspace_id="w1", service_name="s", subdir=".", runtime="node",
        image="node:20-alpine", command="node a.js", container_port=3000,
        allow_inter_service_network=True, allow_outbound_network=True, allow_loopback_preview=False,
        cpu_limit="1.0", memory_limit="512m", pids_limit=64, tmpfs_size="128m",
    )

"""Layer 1: Universal Project Detection & Project Execution Blueprint tests."""

import json
import os
from pathlib import Path

import pytest

from app.schemas.blueprint import ProjectExecutionBlueprint, TechnologyDetection, EvidenceItem
from app.services.blueprint_builder import build_project_execution_blueprint
from app.services.project_detectors import (
    DEFAULT_DETECTOR_REGISTRY,
    DetectionContext,
    DetectorRegistry,
    TechnologyDetector,
)
from app.services.universal_analyzer import analyze_project_universal
from app.services.workspace_service import workspace_service


def _bp(files: dict[str, str], name: str = "test-proj") -> ProjectExecutionBlueprint:
    report = analyze_project_universal(files, project_name=name, local_images=set())
    return ProjectExecutionBlueprint(**report["execution_blueprint"])


def test_react_vite_detection():
    bp = _bp({
        "package.json": json.dumps({
            "scripts": {"dev": "vite", "build": "vite build"},
            "dependencies": {"react": "^18.3.1", "react-dom": "^18.3.1"},
            "devDependencies": {"vite": "^5.4.0"},
        }),
        "package-lock.json": "{}",
        "vite.config.js": "export default { server: { port: 5179 } };",
        "src/main.jsx": "console.log('react');",
    })
    assert bp.detected_project_type == "frontend"
    assert "react" in bp.frameworks
    assert "vite" in bp.build_systems
    assert "npm" in bp.package_managers
    assert any(p.port == 5179 and p.confirmed for p in bp.expected_ports)
    assert bp.preview_capability.supported is True
    assert bp.preview_capability.mode == "web"
    assert bp.confidence_level == "high"


def test_react_vite_without_config_uses_default_port():
    bp = _bp({
        "frontend/package.json": json.dumps({
            "scripts": {"dev": "vite", "build": "vite build"},
            "dependencies": {"react": "^18.2.0", "react-dom": "^18.2.0"},
            "devDependencies": {"vite": "^5.0.0"},
        }),
        "frontend/index.html": "<html><body></body></html>",
        "frontend/src/main.jsx": "console.log('react');",
    })
    assert "vite" in bp.build_systems
    assert any(p.port == 5173 and not p.confirmed for p in bp.expected_ports)


def test_angular_detection():
    bp = _bp({
        "package.json": json.dumps({"dependencies": {"@angular/core": "^18.0.0"}}),
        "angular.json": "{}",
        "tsconfig.json": "{}",
        "src/main.ts": "import { platformBrowserDynamic } from '@angular/platform-browser-dynamic';",
    })
    assert bp.detected_project_type == "frontend"
    assert "angular" in bp.frameworks
    assert any(t.name == "typescript" for t in bp.technologies)


def test_vue_detection():
    bp = _bp({
        "package.json": json.dumps({"dependencies": {"vue": "^3.4.0"}}),
        "vue.config.js": "module.exports = {};",
        "src/main.js": "import { createApp } from 'vue';",
    })
    assert bp.detected_project_type == "frontend"
    assert "vue" in bp.frameworks


def test_node_express_detection():
    bp = _bp({
        "package.json": json.dumps({
            "scripts": {"start": "node index.js"},
            "dependencies": {"express": "^4.19.0"},
        }),
        "yarn.lock": "",
        "index.js": "const express = require('express'); const app = express(); app.listen(4000);",
    })
    assert bp.detected_project_type == "backend"
    assert "express" in bp.frameworks
    assert "yarn" in bp.package_managers
    assert bp.preview_capability.mode == "api"


def test_python_fastapi_detection():
    bp = _bp({
        "requirements.txt": "fastapi==0.115.0\nuvicorn==0.30.0\n",
        "pyproject.toml": '[project]\nrequires-python = ">=3.11"\n',
        "main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
    })
    assert bp.detected_project_type == "backend"
    assert "fastapi" in bp.frameworks
    assert any(r.runtime == "python" and r.version == ">=3.11" for r in bp.runtime_requirements)
    assert any(p.port == 8000 and not p.confirmed for p in bp.expected_ports)


def test_django_detection():
    bp = _bp({
        "requirements.txt": "django>=5.0\n",
        "manage.py": "import django\n",
        "app/settings.py": "INSTALLED_APPS = []\n",
    })
    assert bp.detected_project_type == "backend"
    assert "django" in bp.frameworks
    assert any("manage.py runserver" in c.command for c in bp.startup_commands)


def test_java_spring_boot_detection():
    bp = _bp({
        "pom.xml": (
            "<project><parent><artifactId>spring-boot-starter-parent</artifactId><version>3.2.0</version></parent>"
            "<properties><java.version>17</java.version></properties></project>"
        ),
        "src/main/resources/application.properties": "server.port=9090\n",
        "src/main/java/com/ex/App.java": "@SpringBootApplication public class App {}",
    })
    assert bp.detected_project_type == "backend"
    assert "spring-boot" in bp.frameworks
    assert "maven" in bp.build_systems
    assert any(p.port == 9090 and p.confirmed for p in bp.expected_ports)


def test_go_detection():
    bp = _bp({
        "go.mod": "module example.com/api\n\ngo 1.22\nrequire github.com/gin-gonic/gin v1.9.1\n",
        "go.sum": "",
        "main.go": "package main\nfunc main() {}\n",
    })
    assert bp.detected_project_type == "backend"
    assert "gin" in bp.frameworks
    assert "go-modules" in bp.build_systems
    assert any(t.name == "go" and t.version == "1.22" for t in bp.technologies)


def test_rust_detection():
    bp = _bp({
        "Cargo.toml": '[package]\nname = "api"\nedition = "2021"\n[dependencies]\naxum = "0.7"\n',
        "Cargo.lock": "",
        "src/main.rs": "fn main() {}",
    })
    assert bp.detected_project_type == "backend"
    assert "axum" in bp.frameworks
    assert "cargo" in bp.build_systems


def test_php_laravel_detection():
    bp = _bp({
        "composer.json": json.dumps({"require": {"laravel/framework": "^11.0"}}),
        "composer.lock": "{}",
        "artisan": "#!/usr/bin/env php",
    })
    assert bp.detected_project_type == "backend"
    assert "laravel" in bp.frameworks
    assert "composer" in bp.package_managers


def test_dotnet_detection():
    bp = _bp({
        "WebApi.csproj": '<Project Sdk="Microsoft.NET.Sdk.Web"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>',
        "Program.cs": "var builder = WebApplication.CreateBuilder(args);",
    })
    assert bp.detected_project_type == "backend"
    assert "aspnetcore" in bp.frameworks
    assert any(r.runtime == "dotnet" and r.version == "net8.0" for r in bp.runtime_requirements)


def test_flutter_detection():
    bp = _bp({
        "pubspec.yaml": "name: my_app\nenvironment:\n  sdk: '>=3.2.0 <4.0.0'\ndependencies:\n  flutter:\n    sdk: flutter\n",
        "lib/main.dart": "void main() {}",
    })
    assert bp.detected_project_type == "mobile"
    assert "flutter" in bp.frameworks
    assert "pub" in bp.package_managers


def test_docker_compose_detection_and_graph():
    bp = _bp({
        "docker-compose.yml": (
            "services:\n"
            "  api:\n"
            "    build: ./api\n"
            "    ports:\n"
            "      - '8000:8000'\n"
            "    depends_on:\n"
            "      - db\n"
            "  db:\n"
            "    image: postgres:16\n"
        ),
        "api/requirements.txt": "fastapi\n",
        "api/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
    })
    assert any(t.name == "docker-compose" for t in bp.technologies)
    assert any(n.kind == "database" and n.name == "postgresql" for n in bp.dependency_graph.nodes)
    assert any(e.kind == "compose_depends_on" and e.source == "api" and e.target == "db" for e in bp.dependency_graph.edges)
    assert any(p.port == 8000 and p.confirmed for p in bp.expected_ports)


def test_monorepo_multiple_services_and_api_graph():
    bp = _bp({
        "frontend/package.json": json.dumps({
            "scripts": {"dev": "vite"},
            "dependencies": {"react": "^18.2.0", "vite": "^5.0.0"},
        }),
        "frontend/src/api.js": "export const getItems = () => fetch('/api/items');",
        "backend/requirements.txt": "fastapi\npsycopg2-binary\n",
        "backend/main.py": "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/api/items')\ndef items(): return []\n",
    })
    assert bp.detected_project_type == "monorepo"
    root_paths = {r.path for r in bp.application_roots}
    assert {"frontend", "backend"}.issubset(root_paths)
    assert any(e.kind == "api_call" and e.source == "frontend" and e.target == "backend" for e in bp.dependency_graph.edges)
    assert any(e.kind == "database" and e.target == "db:postgresql" for e in bp.dependency_graph.edges)


def test_static_html_project():
    bp = _bp({
        "index.html": "<!doctype html><html><body><h1>Hello</h1></body></html>",
        "styles.css": "body { color: black; }",
    })
    assert bp.detected_project_type == "static"
    assert bp.preview_capability.supported is True
    assert bp.preview_capability.mode == "static"


def test_cli_applications():
    node_cli = _bp({
        "package.json": json.dumps({"name": "mycli", "bin": {"mycli": "bin/cli.js"}, "dependencies": {"commander": "^12.0.0"}}),
        "bin/cli.js": "#!/usr/bin/env node\n",
    })
    assert node_cli.detected_project_type == "cli"

    py_cli = _bp({
        "pyproject.toml": '[project]\nname = "pycli"\n[project.scripts]\npycli = "pycli:main"\n',
        "pycli.py": "import click\n",
    })
    assert py_cli.detected_project_type == "cli"


def test_unknown_technology_not_misclassified():
    bp = _bp({
        "main.zig": 'const std = @import("std"); pub fn main() void {}',
        "build.custom": "target = native",
    })
    assert bp.detected_project_type == "unknown"
    assert bp.technologies == []
    assert any(u.status == "unknown" for u in bp.unsupported_or_ambiguous)


def test_malformed_manifests_reported_safely():
    bp = _bp({
        "package.json": "{ broken json",
        "pom.xml": "<project><unclosed>",
        "docker-compose.yml": "services:\n  api:\n    ports: [unclosed",
    })
    malformed = [u for u in bp.unsupported_or_ambiguous if u.status == "malformed"]
    assert len(malformed) >= 3


def test_nested_projects_do_not_collapse():
    bp = _bp({
        "package.json": json.dumps({"name": "root-workspace", "private": True}),
        "apps/web/package.json": json.dumps({"dependencies": {"react": "^18.0.0"}}),
        "apps/worker/requirements.txt": "fastapi\n",
        "apps/worker/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
    })
    roots = {r.path for r in bp.application_roots}
    assert "." in roots
    assert "apps/web" in roots
    assert "apps/worker" in roots
    web_root = next(r for r in bp.application_roots if r.path == "apps/web")
    assert "react" in web_root.frameworks
    worker_root = next(r for r in bp.application_roots if r.path == "apps/worker")
    assert "fastapi" in worker_root.frameworks


def test_extensible_detector_registry():
    class CustomElixirDetector(TechnologyDetector):
        id = "custom_elixir"
        name = "Elixir"
        category = "language"

        def detect(self, ctx: DetectionContext) -> list[TechnologyDetection]:
            if "mix.exs" in ctx.root_files:
                return [TechnologyDetection(
                    name="elixir",
                    category="language",
                    app_root=ctx.app_root,
                    confidence=0.95,
                    status="confirmed",
                    evidence=[EvidenceItem(subject="elixir", file="mix.exs", signal="mix.exs", kind="confirmed")],
                )]
            return []

    reg = DetectorRegistry()
    reg.register(CustomElixirDetector())
    bp = build_project_execution_blueprint({"mix.exs": "defmodule App.MixProject do end"}, registry=reg)
    assert any(t.name == "elixir" for t in bp.technologies)


def test_security_secrets_traversal_oversized_and_ignored_dirs(db_session, tmp_path):
    from app.database.models import CodeWorkspace, User

    user = User(id="u-sec", email="sec@example.com", password_hash="x", full_name="Sec User")
    db_session.add(user)
    db_session.commit()

    ws = CodeWorkspace(user_id=user.id, name="sec-ws")
    db_session.add(ws)
    db_session.commit()
    files_dir = workspace_service.get_files_dir(user.id, ws.id)
    files_dir.mkdir(parents=True, exist_ok=True)
    (files_dir / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    (files_dir / ".env").write_text("SUPER_SECRET_TOKEN=do_not_leak_12345\n", encoding="utf-8")
    (files_dir / "node_modules" / "pkg").mkdir(parents=True, exist_ok=True)
    (files_dir / "node_modules" / "pkg" / "index.js").write_text("module.exports = {};", encoding="utf-8")
    (files_dir / "huge.txt").write_text("A" * (600 * 1024), encoding="utf-8")

    # Outside file for symlink escape test (skip symlink creation on Windows if unprivileged)
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("OUTSIDE_SECRET", encoding="utf-8")
    try:
        os.symlink(outside, files_dir / "escape_link.txt")
    except (OSError, NotImplementedError):
        pass

    scanned, meta = workspace_service.read_files_for_detection(ws)
    assert "main.py" in scanned
    assert ".env" not in scanned
    assert "huge.txt" not in scanned
    assert "escape_link.txt" not in scanned
    assert not any("node_modules" in k for k in scanned)
    assert ".env" in meta["skipped_secrets"]
    assert "huge.txt" in meta["skipped_oversized"]

    # Also ensure direct sanitize blocks traversal and secrets
    bp = _bp({
        "../outside.py": "print(1)",
        ".env": "SECRET_KEY=never_appear",
        "app.py": "print('ok')",
    })
    serialized = bp.model_dump_json()
    assert "never_appear" not in serialized
    assert "outside.py" not in serialized


def test_blueprint_api_endpoint(client):
    import io
    import zipfile

    reg = client.post("/api/v1/auth/register", json={
        "email": "bp_api_test@example.com",
        "password": "StrongPassword123!",
        "full_name": "Blueprint Tester",
    })
    assert reg.status_code in (200, 201), reg.text
    headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("requirements.txt", "fastapi\n")
        zf.writestr("main.py", "from fastapi import FastAPI\napp = FastAPI()\n")
    buf.seek(0)
    up = client.post(
        "/api/v1/workspaces/upload-zip",
        files={"file": ("fastapi.zip", buf.getvalue(), "application/zip")},
        headers=headers,
    )
    assert up.status_code == 201, up.text
    ws_id = up.json()["id"]

    resp = client.get(f"/api/v1/workspaces/{ws_id}/universal/blueprint", headers=headers)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["workspace_id"] == ws_id
    assert data["detected_project_type"] == "backend"
    assert "fastapi" in data["frameworks"]

    resp2 = client.get(f"/api/v1/workspaces/{ws_id}/universal/analyze", headers=headers)
    assert resp2.status_code == 200
    assert "execution_blueprint" in resp2.json()
    assert "scan_limits" in resp2.json()

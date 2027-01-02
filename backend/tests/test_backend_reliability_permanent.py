"""Regression tests for permanent backend generation & verification safeguards."""

import asyncio
import sys

import pytest

from app.agent.backend_design_system import build_backend_architecture_rules
from app.agent.project_builder import get_stack_rules
from app.sandbox.docker_runner import create_subprocess_compat, run_process_bounded
from app.sandbox.universal_verifier import (
    _find_python_framework_compat_issues,
    _find_python_undefined_names,
    ensure_python_declared_extras,
)


def test_fastapi_backend_rules_enforce_safe_auth_and_pydantic_v2():
    rules = get_stack_rules(
        {
            "backend": "fastapi",
            "frontend": "react-vite",
            "databases": ["sqlite"],
            "auth_required": True,
        },
        "backend",
        goal="Build a habit tracker with login and signup",
    )
    assert "bcrypt==4.2.1" in rules
    assert "bcrypt==4.0.1" in rules
    assert "app/dependencies.py" in rules
    assert "ConfigDict(from_attributes=True)" in rules
    assert "model_dump()" in rules
    assert "DeclarativeBase" in rules
    assert "datetime.now(timezone.utc)" in rules
    assert "schema_json" in rules


def test_express_backend_rules_use_backend_design_system():
    rules = build_backend_architecture_rules(
        "express",
        db_info={"node_drivers": ["pg"], "env_rule": "Use DATABASE_URL."},
        want_auth=True,
    )
    assert "bcryptjs" in rules
    assert "middleware/auth.js" in rules
    assert "next(err)" in rules


def test_definition_order_name_error_detected_before_runtime():
    files = {
        "backend/app/routers/auth.py": (
            "from fastapi import APIRouter, Depends\n"
            "router = APIRouter()\n\n"
            "@router.get('/me')\n"
            "def me(user = Depends(get_current_user)):\n"
            "    return user\n\n"
            "async def get_current_user():\n"
            "    return {'id': 1}\n"
        ),
    }
    issues = _find_python_undefined_names(files)
    assert any("get_current_user" in msg and "used before definition" in msg for msg in issues), issues


def test_definition_order_clean_when_defined_above_route():
    files = {
        "backend/app/routers/auth.py": (
            "from fastapi import APIRouter, Depends\n"
            "router = APIRouter()\n\n"
            "async def get_current_user():\n"
            "    return {'id': 1}\n\n"
            "@router.get('/me')\n"
            "def me(user = Depends(get_current_user)):\n"
            "    return user\n"
        ),
    }
    issues = _find_python_undefined_names(files)
    assert issues == [], issues


def test_ensure_python_declared_extras_pins_bcrypt_for_passlib():
    files = {
        "backend/requirements.txt": "fastapi==0.111.0\npasslib[bcrypt]==1.7.4\nbcrypt\n",
        "backend/app/main.py": "from fastapi import FastAPI, Form\napp = FastAPI()\n@app.post('/f')\ndef f(x: str = Form(...)): return x\n",
    }
    updated, added = ensure_python_declared_extras(files)
    assert "bcrypt==4.0.1" in updated["backend/requirements.txt"]
    assert "python-multipart" in updated["backend/requirements.txt"]
    assert "backend/requirements.txt:bcrypt==4.0.1" in added
    assert "backend/requirements.txt:python-multipart" in added

    # Already compatible pin stays untouched
    ok_files = {
        "backend/requirements.txt": "passlib[bcrypt]==1.7.4\nbcrypt==4.0.1\n",
        "backend/app/main.py": "x = 1\n",
    }
    updated2, added2 = ensure_python_declared_extras(ok_files)
    assert updated2["backend/requirements.txt"] == ok_files["backend/requirements.txt"]
    assert added2 == []


def test_python_framework_compat_catches_pydantic_v1_shadowing_and_unpinned_passlib():
    files = {
        "backend/requirements.txt": "pydantic==2.7.1\npasslib[bcrypt]==1.7.4\n",
        "backend/app/schemas.py": (
            "from pydantic import BaseModel\n\n"
            "class FormBase(BaseModel):\n"
            "    schema_json: str\n"
            "    class Config:\n"
            "        orm_mode = True\n\n"
            "def convert(obj):\n"
            "    return FormBase.from_orm(obj)\n"
        ),
    }
    issues = _find_python_framework_compat_issues(files)
    assert any("bcrypt==4.0.1" in i for i in issues), issues
    assert any("schema_json" in i for i in issues), issues
    assert any("orm_mode" in i for i in issues), issues
    assert any("from_orm" in i for i in issues), issues


@pytest.mark.skipif(sys.platform != "win32", reason="Windows SelectorEventLoop test")
def test_create_subprocess_compat_on_windows_selector_event_loop():
    async def _run():
        proc = await create_subprocess_compat(
            sys.executable,
            "-c",
            "print('compat-ok')",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, _ = await run_process_bounded(proc, timeout_seconds=5)
        assert proc.returncode == 0
        assert out_b.decode("utf-8").strip() == "compat-ok"

    loop = asyncio.SelectorEventLoop()
    try:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(_run())
    finally:
        loop.close()

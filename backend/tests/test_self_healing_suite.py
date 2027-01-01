import pytest

from app.agent.autonomous import _build_targeted_repair_prompt
from app.sandbox.browser_verifier import smoke_check_live_url
from app.sandbox.container_self_healer import (
    _is_safe_patch_path,
    build_container_repair_prompt,
    extract_failing_paths_from_logs,
    extract_sibling_export_contract,
)


def test_extract_failing_paths_from_python_and_vite_logs():
    files = {
        "backend/app/routers/auth.py": "from fastapi import APIRouter\n",
        "frontend/src/pages/HomePage.jsx": "export default function HomePage() {}\n",
    }
    py_logs = '  File "/workspace/backend/app/routers/auth.py", line 29, in <module>\nRuntimeError: boom'
    assert extract_failing_paths_from_logs(py_logs, files, subdir="backend") == [
        "backend/app/routers/auth.py"
    ]

    vite_logs = "Pre-transform error: src/pages/HomePage.jsx:20:4 Badge is not defined"
    assert extract_failing_paths_from_logs(vite_logs, files, subdir="frontend") == [
        "frontend/src/pages/HomePage.jsx"
    ]

    # Traversal paths must never match
    assert extract_failing_paths_from_logs("/workspace/../../etc/passwd", files) == []


def test_sibling_export_contract_and_container_repair_prompt():
    files = {
        "frontend/src/components/gluestack.jsx": (
            "export const Box = () => null;\n"
            "export const Badge = () => null;\n"
            "export function Button() { return null; }\n"
        ),
        "frontend/src/pages/HomePage.jsx": (
            "import { Box, Button } from '../components/gluestack';\n"
            "export default function HomePage() { return <Badge>Hi</Badge>; }\n"
        ),
    }
    contract = extract_sibling_export_contract(files, ["frontend/src/pages/HomePage.jsx"])
    assert len(contract) == 1
    assert "Box" in contract[0] and "Badge" in contract[0] and "Button" in contract[0]

    prompt = build_container_repair_prompt(
        service_name="frontend",
        runtime="node",
        error_summary="ReferenceError: Badge is not defined",
        logs_excerpt="HomePage.jsx:2",
        workspace_files=files,
        failing_paths=["frontend/src/pages/HomePage.jsx"],
    )
    assert "Exported symbol contract" in prompt
    assert "Badge" in prompt
    assert "frontend/src/pages/HomePage.jsx" in prompt


def test_safe_patch_path_blocks_traversal_and_executables():
    assert _is_safe_patch_path("frontend/src/pages/HomePage.jsx") is True
    assert _is_safe_patch_path("backend/requirements.txt") is True
    assert _is_safe_patch_path("../secret.txt") is False
    assert _is_safe_patch_path("/etc/passwd") is False
    assert _is_safe_patch_path("script.sh") is False
    assert _is_safe_patch_path("evil.exe") is False


def test_targeted_repair_prompt_includes_exported_symbol_contract():
    merged = {
        "frontend/src/components/gluestack.jsx": "export const Box = () => null;\nexport const Badge = () => null;\n",
        "frontend/src/pages/HomePage.jsx": "import { Box } from '../components/gluestack';\nexport default function HomePage() { return <Badge />; }\n",
    }
    report = {
        "failed_checks": [{"name": "jsx_undefined_components", "detail": "frontend/src/pages/HomePage.jsx: Badge"}],
        "diagnosis": {"targeted_files": ["frontend/src/pages/HomePage.jsx"], "findings": []},
    }
    prompt = _build_targeted_repair_prompt(
        "Student Portal", report, merged, attempt=1, max_attempts=3
    )
    assert "EXPORTED SYMBOL CONTRACT FOR SIBLING FILES" in prompt
    assert "frontend/src/components/gluestack.jsx" in prompt
    assert "Badge" in prompt


@pytest.mark.asyncio
async def test_smoke_check_live_url_rejects_non_loopback():
    res = await smoke_check_live_url("http://example.com/")
    assert res["status"] == "SKIPPED"
    assert "loopback" in res["reason"].lower()

    res_ext = await smoke_check_live_url("https://127.0.0.1:8000/")
    assert res_ext["status"] == "SKIPPED"


def test_agent_and_chat_schemas_expose_allow_network_default_false():
    from app.schemas.agent import AgentGoalRequest
    from app.schemas.chat import SendMessageRequest

    assert AgentGoalRequest(goal="Build a portal").allow_network is False
    assert AgentGoalRequest(goal="Build a portal", allow_network=True).allow_network is True
    assert SendMessageRequest(content="Build a portal").allow_network is False
    assert SendMessageRequest(content="Build a portal", allow_network=True).allow_network is True

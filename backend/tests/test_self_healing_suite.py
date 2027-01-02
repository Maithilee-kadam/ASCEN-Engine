import pytest

from app.agent.autonomous import _build_targeted_repair_prompt
from app.sandbox.browser_verifier import smoke_check_live_url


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

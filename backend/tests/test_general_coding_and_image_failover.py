import io
import httpx
import pytest
from PIL import Image
from app.agent.coding_classifier import classify_coding_request
from app.agent.project_builder import (
    detect_project_stack,
    parse_multi_file_output,
    verify_project_files,
)
from app.core.exceptions import ProviderRateLimitError
from app.integrations.base import ProviderImageResponse
from app.integrations.pollinations import PollinationsProvider
from app.router.omni_router import OmniRouter, get_active_cooldown
from tests.conftest import MockAIProvider


def _make_webp_bytes(size=(64, 64), color=(100, 140, 230)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="WEBP")
    return buf.getvalue()


def test_coding_intent_classifier_all_categories():
    cases = [
        ("Write a Python palindrome program", "code_generation", False),
        ("Explain inheritance in Java and generate an example", "code_explanation", False),
        ("Fix this asynchronous JavaScript function", "debugging", False),
        ("Solve Two Sum in Python", "dsa", False),
        ("SQL query to find duplicate database records", "sql", False),
        ("Fix a FastAPI error when validating JSON", "debugging", False),
        ("Optimize a Python function for better performance", "code_optimization", False),
        ("Build a React dashboard", "frontend_development", True),
        ("Create a FastAPI REST API with PostgreSQL", "api_development", True),
        ("Create an e-commerce application using React and Express and MongoDB", "fullstack_development", True),
        ("Build a house-price prediction project using Python and Scikit-learn", "ai_ml", True),
        ("Build a PDF question-answering application with RAG and FastAPI", "generative_ai", True),
        ("Create a Python file organizer automation script", "automation", False),
        ("Generate unit tests for a FastAPI API", "testing", False),
        ("Review this existing Python project code", "code_review", False),
        ("Generate a complete README for my project", "documentation", False),
        ("Write a Dockerfile and docker-compose deployment config", "deployment", False),
        ("What is the difference between list and tuple in Python?", "coding_question", False),
    ]
    for prompt, expected_cat, expected_proj in cases:
        res = classify_coding_request(prompt)
        assert res.category == expected_cat, f"{prompt!r}: got {res.category!r}, expected {expected_cat!r}"
        assert res.is_project_generation is expected_proj, (
            f"{prompt!r}: is_project_generation={res.is_project_generation}, expected {expected_proj}"
        )


def test_general_project_stack_detection_is_dynamic():
    s1 = detect_project_stack("Build an AI resume analyzer using React, FastAPI and MySQL.")
    assert s1["frontend"] == "react-vite"
    assert s1["backend"] == "fastapi"
    assert "mysql" in s1["databases"]
    assert s1["is_fullstack"] is True
    assert "resume" in s1["slug"]

    s2 = detect_project_stack("Build a house-price prediction project using Python and Scikit-learn")
    assert s2["has_frontend"] is False
    assert "scikit-learn" in s2["ai_ml"]
    assert "python" in s2["languages"]

    s3 = detect_project_stack("Create a simple school management system using React Vite and Spring Boot.")
    assert s3["is_spring_react"] is True
    assert s3["is_fullstack"] is True


def test_verify_project_files_python_ast_and_nested_readme():
    raw = """
=== FILE: app/main.py ===
```python
from fastapi import FastAPI
app = FastAPI()

@app.get("/api/health")
def health():
    return {"ok": True}
```
=== FILE: requirements.txt ===
```text
fastapi
uvicorn
```
=== FILE: README.md ===
```markdown
# Resume Analyzer
```text
app/main.py
```
Run: `uvicorn app.main:app`
```
"""
    files = parse_multi_file_output(raw)
    assert "app/main.py" in files
    assert "Run:" in files["README.md"]

    stack = detect_project_stack("Create a FastAPI REST API")
    report = verify_project_files(files, stack)
    assert report["passed"] is True, report["issues"]
    assert any(c["name"] == "python_syntax_valid" and c["passed"] for c in report["checks"])

    # Inject a real Python syntax error -> static AST verifier MUST catch it!
    bad = dict(files)
    bad["app/main.py"] = "def broken(:\n    pass\n"
    bad_report = verify_project_files(bad, stack)
    assert bad_report["passed"] is False
    assert any(c["name"] == "python_syntax_valid" and not c["passed"] for c in bad_report["checks"])


@pytest.mark.asyncio
async def test_pollinations_402_free_limit_cools_down_and_fails_over_to_aihorde(
    db_session, restore_providers
):
    primary = MockAIProvider(
        "pollinations",
        configured=True,
        error=ProviderRateLimitError(
            "pollinations/default free interval limit (402 FREE_LIMIT, cooldown=45s)",
            is_daily_quota=False,
            reset_after_seconds=45.0,
        ),
    )

    class BackupHordeMock(MockAIProvider):
        async def generate_image(self, prompt, model_id, width=768, height=768, timeout_seconds=60.0):
            self.calls.append({"type": "image", "prompt": prompt, "model_id": model_id})
            return ProviderImageResponse(
                image_bytes=_make_webp_bytes(size=(64, 64)),
                mime_type="image/webp",
                provider=self.name,
                model_id=model_id,
                latency_ms=30,
            )

    backup = BackupHordeMock("aihorde", configured=True)
    restore_providers.register(primary)
    restore_providers.register(backup)
    restore_providers.register(MockAIProvider("huggingface", configured=False))

    router = OmniRouter(registry=restore_providers)
    res1 = await router.route_image(db_session, prompt="colorful flowers")
    assert res1.provider == "aihorde"
    assert res1.mime_type == "image/webp"
    assert len(primary.calls) == 1
    assert len(backup.calls) == 1
    assert get_active_cooldown("pollinations", "default") is not None

    # Second immediate request MUST skip cooled-down Pollinations and go straight to AI Horde!
    res2 = await router.route_image(db_session, prompt="mountain landscape")
    assert res2.provider == "aihorde"
    assert len(primary.calls) == 1
    assert len(backup.calls) == 2


@pytest.mark.asyncio
async def test_pollinations_maps_402_free_limit_to_rate_limit_error(monkeypatch):
    from app.integrations import pollinations as pol_mod

    class FakeResp:
        status_code = 402
        headers = {}
        text = '{"status":402,"error":{"code":"FREE_LIMIT","message":"Free limit reached. Retry after 37s"}}'
        content = b""

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **kw):
            return FakeResp()

    monkeypatch.setattr(pol_mod.httpx, "AsyncClient", FakeClient)
    prov = PollinationsProvider()
    monkeypatch.setattr(prov, "is_configured", lambda: True)
    with pytest.raises(ProviderRateLimitError) as exc_info:
        await prov.generate_image("modern city", "default")
    assert exc_info.value.is_daily_quota is False
    assert exc_info.value.reset_after_seconds == 37.0

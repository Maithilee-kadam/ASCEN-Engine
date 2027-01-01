"""P1-1: Core Integration Reliability regression tests (F1-F6).

Covers:
1. F1: Rejected stub files cannot re-enter staging or final ZIPs via dep_context / completed_outputs.
2. F2: Invalid repairs cannot overwrite valid files or original provenance; valid repairs still work.
3. F3: Multi-hop run_goal -> resume_goal -> resume_goal preserves blueprint & provenance on parent.checkpoint_json.
4. F4 + F9: _resolve_honest_task_status covers all 5 verification statuses with & without bundle;
   verify_goal_bundle() upgrades FULLY_VERIFIED and downgrades FAILED / NEEDS_REVIEW.
5. F5: Ambiguous generic 'management system' prompt returns 422 invalid_requirements;
   specific HMS prompt with concrete modules passes.
6. F6: Modular React create form delegated to directly imported *Form component passes;
   read-only page without form still fails.
"""

import json
import zipfile
from unittest.mock import AsyncMock, patch

import pytest

from app.agent.autonomous import AutonomousAgentEngine, _resolve_honest_task_status
from app.agent.project_builder import (
    detect_project_stack,
    extract_structured_requirements,
    validate_functional_requirements,
)
from app.agent.task_failover import SafeFileStaging, model_degradation_tracker
from app.database.models import FileRecord, Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import (
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    VERIFICATION_FAILED,
    VERIFICATION_FULLY_VERIFIED,
    VERIFICATION_NEEDS_REVIEW,
    VERIFICATION_PARTIALLY_VERIFIED,
    VERIFICATION_UNCOMPILED,
    universal_verifier,
)
from app.security.file_validation import resolve_user_storage_path
from tests.conftest import MockAIProvider
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


def _simple_bp() -> dict:
    return {
        "folders": ["backend/app", "backend/app/routes"],
        "required_files": [
            {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "deps"},
            {"path": "backend/app/config.py", "layer": "backend_core", "purpose": "cfg"},
            {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "entry"},
        ],
        "dependencies": {"python": ["fastapi", "uvicorn", "pydantic-settings"], "node": []},
        "entry_points": {"backend": "backend/app/main.py"},
        "api_endpoints": [],
        "contracts": [],
    }


def _fake_report(overall: str, v_status: str, *, passed: bool = True) -> dict:
    return {
        "project_name": "notes-api",
        "profile": {"architecture": "backend", "languages": ["python"], "frontend_frameworks": [], "backend_frameworks": ["fastapi"]},
        "total_files": 3,
        "overall_status": overall,
        "verification_status": v_status,
        "fully_verified": v_status == VERIFICATION_FULLY_VERIFIED,
        "passed": passed,
        "label": v_status,
        "stages": {
            "generated": STATUS_PASSED,
            "static": STATUS_PASSED if passed else "FAILED",
            "dependencies": STATUS_PASSED if v_status == VERIFICATION_FULLY_VERIFIED else STATUS_NOT_EXECUTED,
            "build": STATUS_PASSED if v_status in (VERIFICATION_FULLY_VERIFIED, VERIFICATION_PARTIALLY_VERIFIED) else STATUS_NOT_EXECUTED,
            "tests": STATUS_PASSED if v_status == VERIFICATION_FULLY_VERIFIED else STATUS_NOT_EXECUTED,
            "runtime": STATUS_PASSED if v_status == VERIFICATION_FULLY_VERIFIED else STATUS_NOT_EXECUTED,
        },
        "checks": [{"name": "ok", "passed": passed, "status": STATUS_PASSED if passed else "FAILED", "required": True, "detail": "ok"}],
        "failed_checks": [] if passed else [{"name": "ok", "passed": False, "status": "FAILED", "required": True, "detail": "bad"}],
        "issues": [] if passed else ["ok: bad"],
        "completeness_summary": {},
        "diagnosis": {"primary_category": "none" if passed else "runtime_error", "findings": []},
        "not_executed_reasons": [] if v_status == VERIFICATION_FULLY_VERIFIED else ["Docker unavailable."],
        "execution_logs": [],
    }


# --- F4 + F9: Centralized honest status mapping ---
@pytest.mark.parametrize(
    "overall,v_status,has_bundle,expected_status,expected_fully",
    [
        ("FULLY VERIFIED", VERIFICATION_FULLY_VERIFIED, True, "completed", True),
        ("PARTIALLY VERIFIED", VERIFICATION_PARTIALLY_VERIFIED, True, "completed_unverified", False),
        ("PARTIALLY VERIFIED", VERIFICATION_UNCOMPILED, True, "completed_unverified", False),
        ("FAILED", VERIFICATION_NEEDS_REVIEW, True, "needs_review", False),
        ("FAILED", VERIFICATION_FAILED, True, "failed", False),
        ("PARTIALLY VERIFIED", VERIFICATION_UNCOMPILED, False, "completed", False),
        ("FULLY VERIFIED", VERIFICATION_FULLY_VERIFIED, False, "completed", True),
        ("FAILED", VERIFICATION_FAILED, False, "completed", False),
    ],
)
def test_resolve_honest_task_status_all_five_statuses(overall, v_status, has_bundle, expected_status, expected_fully):
    res = _resolve_honest_task_status(
        {"overall_status": overall, "verification_status": v_status},
        has_bundle=has_bundle,
    )
    assert res["status"] == expected_status
    assert res["completion_status"] == expected_status
    assert res["fully_verified"] is expected_fully
    if expected_status == "completed":
        assert res["incomplete_reason"] is None
    else:
        assert res["incomplete_reason"]


# --- F1: Rejected stub files cannot be resurrected from dep_context ---
@pytest.mark.asyncio
async def test_f1_rejected_stub_file_never_resurrected_from_dep_context(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p11_f1@example.com", full_name="F1", password_hash="x")
    db_session.add(user)
    db_session.commit()

    parent = Task(user_id=user.id, title="Goal", description="Create FastAPI API", task_type="reasoning", status="running")
    db_session.add(parent)
    db_session.commit()
    pack = Task(user_id=user.id, parent_task_id=parent.id, title="Pack", description="Pack", task_type="tool", status="running")
    db_session.add(pack)
    db_session.commit()

    staging = SafeFileStaging()
    # Only requirements.txt and main.py are legitimately staged; config.py was rejected!
    staging.stage_and_merge(
        task_id="build",
        candidate_files={
            "backend/requirements.txt": "fastapi\nuvicorn\n",
            "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        },
        source_batch="backend_core",
        source_provider="gemini",
        source_model_id="gemini-2.5-pro",
    )
    raw_dep_context = {
        "build": (
            "=== FILE: backend/app/config.py ===\n```python\n# TODO implement me\npass\n```\n=== END FILE ===\n"
        )
    }

    restore_providers.register(MockAIProvider("gemini", configured=True, reply_text=""))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    _, _, report, zip_rec, _, blockers = await engine._verify_repair_and_package(
        db_session,
        db_lock=__import__("asyncio").Lock(),
        user_id=user.id,
        task_obj=pack,
        parent_task=parent,
        cleaned_goal="Create a FastAPI API",
        stack=detect_project_stack("Create a FastAPI API"),
        staging=staging,
        dep_context=raw_dep_context,
        blueprint=_simple_bp(),
        plan_snapshot=[],
        completed_keys=["build_project"],
        max_repair_attempts=0,
    )
    # Stub config.py MUST NOT be resurrected into staging, and Stage 5.1.2 blocks ZIP creation when required files are missing!
    assert "backend/app/config.py" not in staging.files
    assert any("backend/app/config.py" in b for b in blockers)
    assert zip_rec is None
    assert report.get("packaging_failed") is True


# --- F2: Invalid repair cannot overwrite valid file or provenance; valid repair still works ---
@pytest.mark.asyncio
async def test_f2_invalid_repair_preserves_working_file_and_provenance(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p11_f2@example.com", full_name="F2", password_hash="x")
    db_session.add(user)
    db_session.commit()

    parent = Task(user_id=user.id, title="Goal", description="Create FastAPI API", task_type="reasoning", status="running")
    db_session.add(parent)
    db_session.commit()
    pack = Task(user_id=user.id, parent_task_id=parent.id, title="Pack", description="Pack", task_type="tool", status="running")
    db_session.add(pack)
    db_session.commit()

    staging = SafeFileStaging()
    original_main = "from fastapi import FastAPI\napp = FastAPI(title='original')\n"
    staging.stage_and_merge(
        task_id="build",
        candidate_files={
            "backend/requirements.txt": "fastapi\nuvicorn\n",
            "backend/app/main.py": original_main,
        },
        source_batch="backend_entry",
        source_provider="openrouter",
        source_model_id="nvidia/nemotron-3-ultra-550b-a55b:free",
    )

    class BadRepairProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            return ProviderChatResponse(
                content="=== FILE: backend/app/main.py ===\n```python\n# TODO implement me\npass\n```\n=== END FILE ===\n",
                provider="gemini",
                model_id="gemini-3.1-flash-lite",
                tokens_out=30,
            )

    restore_providers.register(BadRepairProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    await engine._verify_repair_and_package(
        db_session,
        db_lock=__import__("asyncio").Lock(),
        user_id=user.id,
        task_obj=pack,
        parent_task=parent,
        cleaned_goal="Create a FastAPI API",
        stack=detect_project_stack("Create a FastAPI API"),
        staging=staging,
        dep_context={},
        blueprint=_simple_bp(),  # config.py missing -> triggers repair
        plan_snapshot=[],
        completed_keys=["build_project"],
        max_repair_attempts=1,
    )
    # Original working file and its provenance MUST remain untouched!
    assert staging.files["backend/app/main.py"] == original_main
    assert staging.export_provenance()["backend/app/main.py"]["provider"] == "openrouter"
    assert pack.checkpoint_json["repair_stop_reason"] == "invalid_repair_output"
    assert model_degradation_tracker.get_status("gemini", "gemini-3.1-flash-lite")["recent_failure_count"] >= 1


@pytest.mark.asyncio
async def test_f2_valid_repair_still_succeeds(db_session, restore_providers, tmp_path, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p11_f2ok@example.com", full_name="F2OK", password_hash="x")
    db_session.add(user)
    db_session.commit()

    parent = Task(user_id=user.id, title="Goal", description="Create FastAPI API", task_type="reasoning", status="running")
    db_session.add(parent)
    db_session.commit()
    pack = Task(user_id=user.id, parent_task_id=parent.id, title="Pack", description="Pack", task_type="tool", status="running")
    db_session.add(pack)
    db_session.commit()

    staging = SafeFileStaging()
    staging.stage_and_merge(
        task_id="build",
        candidate_files={
            "backend/requirements.txt": "fastapi\nuvicorn\npydantic-settings\n",
            "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        },
        source_batch="backend_entry",
        source_provider="openrouter",
        source_model_id="nvidia/nemotron-3-ultra-550b-a55b:free",
    )

    class GoodRepairProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            return ProviderChatResponse(
                content=(
                    "=== FILE: backend/app/config.py ===\n```python\n"
                    "from pydantic_settings import BaseSettings\nclass Settings(BaseSettings):\n    name: str = 'ok'\n```\n=== END FILE ===\n"
                ),
                provider="gemini",
                model_id="gemini-2.5-pro",
                tokens_out=120,
            )

    restore_providers.register(GoodRepairProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    _, _, _, _, _, blockers = await engine._verify_repair_and_package(
        db_session,
        db_lock=__import__("asyncio").Lock(),
        user_id=user.id,
        task_obj=pack,
        parent_task=parent,
        cleaned_goal="Create a FastAPI API",
        stack=detect_project_stack("Create a FastAPI API"),
        staging=staging,
        dep_context={},
        blueprint=_simple_bp(),
        plan_snapshot=[],
        completed_keys=["build_project"],
        max_repair_attempts=1,
    )
    assert blockers == []
    assert "backend/app/config.py" in staging.files
    assert staging.export_provenance()["backend/app/config.py"]["batch_key"] == "repair:1"
    assert staging.export_provenance()["backend/app/main.py"]["provider"] == "openrouter"


# --- F3: Multi-hop resume preserves blueprint & provenance on parent.checkpoint_json ---
@pytest.mark.asyncio
async def test_f3_multi_hop_resume_preserves_parent_checkpoint_data(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p11_f3@example.com", full_name="F3", password_hash="x")
    db_session.add(user)
    db_session.commit()

    bp = _simple_bp()
    parent = Task(
        user_id=user.id,
        title="Goal: Create FastAPI API",
        description="Create a FastAPI API",
        task_type="reasoning",
        status="failed",
        checkpoint_json={
            "blueprint": bp,
            "batch_provenance": [
                {
                    "batch_key": "backend_core",
                    "provider": "openrouter",
                    "model_id": "nvidia/nemotron-3-ultra-550b-a55b:free",
                    "tokens_out": 400,
                    "output_chars": 1500,
                    "finish_reason": "STOP",
                    "truncated": False,
                    "files_received": 2,
                    "files_expected": 2,
                }
            ],
            "file_provenance": {
                "backend/requirements.txt": {
                    "batch_key": "backend_core",
                    "provider": "openrouter",
                    "model_id": "nvidia/nemotron-3-ultra-550b-a55b:free",
                    "version": 1,
                }
            },
        },
    )
    db_session.add(parent)
    db_session.commit()

    sub_build = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Build",
        description="Build FastAPI API",
        task_type="code",
        status="failed",
        context_json={"key": "build_project"},
        checkpoint_json={"blueprint": bp},
    )
    sub_pack = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Pack",
        description="Pack",
        task_type="tool",
        status="failed",
        context_json={"key": "save_verify_project", "tool": "save_verify_project"},
    )
    db_session.add_all([sub_build, sub_pack])
    db_session.commit()
    sub_pack.dependencies = [sub_build.id]
    db_session.commit()

    restore_providers.register(
        MockAIProvider("gemini", configured=True, reply_text="not structured files")
    )
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    # First resume fails, MUST still preserve blueprint & provenance on parent.checkpoint_json
    r1 = await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    assert r1.status == "failed"
    db_session.refresh(parent)
    assert parent.checkpoint_json["blueprint"]["required_files"]
    assert parent.checkpoint_json["file_provenance"]["backend/requirements.txt"]["provider"] == "openrouter"
    assert any(b["batch_key"] == "backend_core" for b in parent.checkpoint_json["batch_provenance"])

    # Second resume succeeds with healthy mock provider, preserving earlier provenance on requirements.txt!
    class HealthyProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "STAGE: Core" in p:
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/config.py ===\n```python\nfrom pydantic_settings import BaseSettings\nclass Settings(BaseSettings):\n    name: str = 'ok'\n```\n=== END FILE ===\n"
                    ),
                    provider="gemini",
                    model_id="gemini-2.5-pro",
                    tokens_out=200,
                )
            return ProviderChatResponse(
                content="=== FILE: backend/app/main.py ===\n```python\nfrom fastapi import FastAPI\nfrom app.config import Settings\napp = FastAPI()\n```\n=== END FILE ===\n",
                provider="gemini",
                model_id="gemini-2.5-pro",
                tokens_out=150,
            )

    sub_req = Task(
        user_id=user.id,
        parent_task_id=parent.id,
        title="Backend manifest",
        description="Manifest",
        task_type="code",
        status="completed",
        context_json={"key": "manifest"},
        result_text="=== FILE: backend/requirements.txt ===\n```text\nfastapi\nuvicorn\npydantic-settings\n```\n=== END FILE ===\n",
        checkpoint_json={"file_provenance": parent.checkpoint_json["file_provenance"]},
    )
    db_session.add(sub_req)
    db_session.commit()

    restore_providers.register(HealthyProvider("gemini", configured=True))
    r2 = await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent.id)
    assert r2.status == "completed_unverified", r2.summary
    db_session.refresh(parent)
    assert parent.checkpoint_json["file_provenance"]["backend/requirements.txt"]["provider"] == "openrouter"
    assert parent.checkpoint_json["file_provenance"]["backend/app/main.py"]["provider"] == "gemini"


# --- F4: verify_goal_bundle() upgrades FULLY_VERIFIED and downgrades FAILED / NEEDS_REVIEW ---
@pytest.mark.asyncio
async def test_f4_reverify_upgrades_and_downgrades_task_status(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p11_f4@example.com", full_name="F4", password_hash="x")
    db_session.add(user)
    db_session.commit()

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    from app.agent.project_builder import save_project_bundle

    zip_rec, bundle_art = save_project_bundle(
        db_session,
        user_id=user.id,
        project_slug="demo",
        files={"backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n"},
        verification=_fake_report("PARTIALLY VERIFIED", VERIFICATION_UNCOMPILED, passed=True),
    )
    parent = Task(
        user_id=user.id,
        title="Goal: Demo",
        description="Create a FastAPI API",
        task_type="reasoning",
        status="completed_unverified",
        progress=100,
        result_data={
            "file_ids": [zip_rec.id],
            "verification_status": VERIFICATION_UNCOMPILED,
            "completion_status": "completed_unverified",
            "fully_verified": False,
            "artifacts": [{**bundle_art, "status": "completed_unverified"}],
        },
    )
    db_session.add(parent)
    db_session.commit()

    # 1. Re-verify -> FULLY_VERIFIED upgrades status to completed
    full_rep = _fake_report("FULLY VERIFIED", VERIFICATION_FULLY_VERIFIED, passed=True)
    with patch.object(engine, "_verify_with_temp_workspace", new=AsyncMock(return_value=full_rep)):
        out = await engine.verify_goal_bundle(db_session, user_id=user.id, goal_task_id=parent.id)
    db_session.refresh(parent)
    assert out["status"] == "completed"
    assert parent.status == "completed"
    assert parent.result_data["fully_verified"] is True
    assert parent.result_data["incomplete_reason"] is None
    assert parent.result_data["artifacts"][0]["status"] == "completed"

    # 2. Re-verify -> NEEDS_REVIEW downgrades status honestly
    nr_rep = _fake_report("FAILED", VERIFICATION_NEEDS_REVIEW, passed=False)
    with patch.object(engine, "_verify_with_temp_workspace", new=AsyncMock(return_value=nr_rep)):
        out_nr = await engine.verify_goal_bundle(db_session, user_id=user.id, goal_task_id=parent.id)
    db_session.refresh(parent)
    assert out_nr["status"] == "needs_review"
    assert parent.status == "needs_review"
    assert parent.result_data["fully_verified"] is False
    assert parent.result_data["incomplete_reason"]

    # 3. Re-verify -> FAILED downgrades status honestly
    fail_rep = _fake_report("FAILED", VERIFICATION_FAILED, passed=False)
    with patch.object(engine, "_verify_with_temp_workspace", new=AsyncMock(return_value=fail_rep)):
        out_fail = await engine.verify_goal_bundle(db_session, user_id=user.id, goal_task_id=parent.id)
    db_session.refresh(parent)
    assert out_fail["status"] == "failed"
    assert parent.status == "failed"
    assert parent.result_data["fully_verified"] is False


# --- F5: Ambiguous management-system prompt rejected; specific HMS passes ---
@pytest.mark.asyncio
async def test_f5_ambiguous_management_system_rejected_and_specific_hms_passes(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="p11_f5@example.com", full_name="F5", password_hash="x")
    db_session.add(user)
    db_session.commit()

    class UnhelpfulPlanner(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            return ProviderChatResponse(content='{"modules": []}', provider="gemini", model_id=model_id)

    restore_providers.register(UnhelpfulPlanner("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Build a React Spring Boot management system",
        generate_assets=False,
    )
    assert res.status == "failed"
    assert "ambiguous" in res.summary.lower() or "requirement" in res.summary.lower()

    # Specific HMS prompt with concrete modules still passes extraction cleanly
    hms_goal = (
        "Create a Hospital Management System using React and Spring Boot.\n"
        "Include:\n"
        "- Patient management\n"
        "- Doctor management\n"
        "- Appointments\n"
        "- Billing\n"
    )
    hms_reqs = extract_structured_requirements(hms_goal, detect_project_stack(hms_goal))
    assert hms_reqs.valid is True
    tokens = {m.token for m in hms_reqs.modules}
    assert {"patient", "doctor", "appointment", "billing"}.issubset(tokens)


# --- F6: Modular React create form passes; read-only page still fails ---
def test_f6_modular_react_create_form_passes_and_readonly_still_fails():
    goal = "Create a school management system using React Vite and Spring Boot."
    stack = detect_project_stack(goal)
    reqs = extract_structured_requirements(goal, stack)
    base_backend = {
        "backend/pom.xml": "<project><artifactId>school</artifactId></project>",
        "backend/src/main/resources/application.properties": "spring.datasource.url=jdbc:h2:mem:school",
        "backend/src/main/java/com/app/Application.java": "public class Application {}",
        "backend/src/main/java/com/app/entity/School.java": "public class School { private Long id; }",
        "backend/src/main/java/com/app/repository/SchoolRepository.java": "public interface SchoolRepository {}",
        "backend/src/main/java/com/app/service/SchoolService.java": (
            "public class SchoolService {\n"
            "  private final SchoolRepository repo;\n"
            "  public Object listAll() { return repo.findAll(); }\n"
            "  public Object create(Object s) { return repo.save(s); }\n"
            "  public Object update(Long id, Object s) { return repo.save(s); }\n"
            "  public void delete(Long id) { repo.deleteById(id); }\n"
            "}\n"
        ),
        "backend/src/main/java/com/app/controller/SchoolController.java": (
            "@RestController @RequestMapping('/api/schools')\n"
            "public class SchoolController {\n"
            "  private final SchoolService service;\n"
            "  @GetMapping public Object list() { return service.listAll(); }\n"
            "  @PostMapping public Object create(@RequestBody Object s) { return service.create(s); }\n"
            "  @PutMapping('/{id}') public Object update(@PathVariable Long id, @RequestBody Object s) { return service.update(id, s); }\n"
            "  @DeleteMapping('/{id}') public void delete(@PathVariable Long id) { service.delete(id); }\n"
            "}\n"
        ),
    }

    # Positive: <form onSubmit={...}> lives inside directly imported StudentForm.jsx
    modular_files = {
        **base_backend,
        "frontend/src/components/StudentForm.jsx": (
            "export default function StudentForm({ onSave }) {\n"
            "  return <form onSubmit={onSave}><input name='name' /><button type='submit'>Add</button></form>;\n"
            "}\n"
        ),
        "frontend/src/pages/SchoolPage.jsx": (
            "import { useEffect, useState } from 'react';\n"
            "import StudentForm from '../components/StudentForm';\n"
            "import { listSchools, createSchool, updateSchool, deleteSchool } from '../services/api';\n"
            "export default function SchoolPage() {\n"
            "  const [items, setItems] = useState([]);\n"
            "  const [loading, setLoading] = useState(false);\n"
            "  const [error, setError] = useState('');\n"
            "  const [editing, setEditing] = useState(null);\n"
            "  useEffect(() => { listSchools().then(setItems).catch(() => setError('err')).finally(() => setLoading(false)); }, []);\n"
            "  const handleSave = async (e) => { e.preventDefault(); if (editing) await updateSchool(editing.id, {}); else await createSchool({}); };\n"
            "  if (loading) return <p>Loading...</p>;\n"
            "  return <div>{error && <p>{error}</p>}<StudentForm onSave={handleSave} />{items.length === 0 ? <p>No items</p> : items.map(i => <div key={i.id}><button onClick={() => setEditing(i)}>Edit</button><button onClick={() => deleteSchool(i.id)}>Delete</button></div>)}</div>;\n"
            "}\n"
        ),
    }
    res_ok = validate_functional_requirements(modular_files, goal, stack, requirements=reqs)
    create_ok = next(r for r in res_ok["results"] if r["capability"] == "frontend.crud.create" and r["module"] == "school")
    assert create_ok["status"] == "PASS", create_ok

    # Negative: read-only page with NO form component still fails
    readonly_files = {
        **base_backend,
        "frontend/src/pages/SchoolPage.jsx": (
            "import { useEffect, useState } from 'react';\n"
            "import { listSchools } from '../services/api';\n"
            "export default function SchoolPage() {\n"
            "  const [items, setItems] = useState([]);\n"
            "  useEffect(() => { listSchools().then(setItems); }, []);\n"
            "  return <ul>{items.map(i => <li key={i.id}>{i.name}</li>)}</ul>;\n"
            "}\n"
        ),
    }
    res_bad = validate_functional_requirements(readonly_files, goal, stack, requirements=reqs)
    create_bad = next(r for r in res_bad["results"] if r["capability"] == "frontend.crud.create" and r["module"] == "school")
    assert create_bad["status"] == "FAIL", create_bad

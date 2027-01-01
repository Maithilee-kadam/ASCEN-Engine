"""P0 Blueprint Enforcement & Requirement Coverage regression tests.

Covers all findings from the read-only investigation of hospital-management-system-include:
1. Exact eight-feature HMS prompt extraction.
2. Numbered and bulleted requirements with trailing periods, semicolons, and colons.
3. Authentication requirement extraction without colliding with Patient CRUD.
4. Invalid blueprint blocks downstream backend/frontend/docs generation.
5. Orphan Doctor.java model blocks generation.
6. Missing Appointment and Department modules block generation.
7. Corrected blueprint passes validation and proceeds cleanly.
8. Failed correction stops generation honestly with blueprint_blocked metadata.
9. Completion gate detects missing requested modules (never equates planned files == requirements).
10. Partial ZIP is preserved as needs_review without claiming successful completion.
"""

import json

import pytest

from app.agent.autonomous import (
    AutonomousAgentEngine,
    evaluate_completion_gate,
)
from app.agent.project_builder import (
    detect_project_stack,
    extract_requested_modules,
    validate_blueprint_for_stack,
    validate_generated_modules,
)
from app.database.models import Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import universal_verifier
from tests.conftest import MockAIProvider
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


_EXACT_8_FEATURE_HMS_PROMPT = """Create a complete Hospital Management System using React + Vite, Java Spring Boot and SQLite.

Include:
1. Admin dashboard with statistics.
2. Patient management with complete CRUD.
3. Doctor management with complete CRUD.
4. Appointment booking and management.
5. Department management.
6. Patient registration and login.
7. Medical records.
8. Billing and payment records.

Requirements:
- Separate frontend and backend folders.
- Complete backend entities, repositories, services and REST controllers.
- Functional React pages, forms, navigation and API integration.
- SQLite database persistence.
- Authentication and validation.
- Correct frontend/backend API endpoints and matching data fields.
- All dependencies and configuration files.
- Actual working source code, not placeholders.
- Run available verification and repair steps.
- Generate a downloadable ZIP and detailed verification report.
- Clearly identify anything that could not be built or tested.

Do not omit requested modules."""


def _make_full_hms_8_module_bp() -> dict:
    """Complete valid React + Spring Boot + SQLite blueprint covering all 8 requested HMS areas."""
    req_files = [
        {"path": "backend/pom.xml", "layer": "backend_core", "purpose": "Maven config"},
        {"path": "backend/src/main/resources/application.properties", "layer": "backend_core", "purpose": "SQLite config"},
        {"path": "backend/src/main/java/com/app/Application.java", "layer": "backend_entry", "purpose": "Main"},
        {"path": "frontend/package.json", "layer": "frontend_core", "purpose": "Node deps"},
        {"path": "frontend/index.html", "layer": "frontend_core", "purpose": "HTML entry"},
        {"path": "frontend/vite.config.js", "layer": "frontend_core", "purpose": "Vite config"},
        {"path": "frontend/src/main.jsx", "layer": "frontend_core", "purpose": "React entry"},
        {"path": "frontend/src/services/api.js", "layer": "frontend_core", "purpose": "Axios client"},
        {"path": "frontend/src/index.css", "layer": "frontend_ui", "purpose": "Styles"},
        {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "Router root"},
        {"path": "frontend/src/pages/DashboardPage.jsx", "layer": "frontend_ui", "purpose": "Admin dashboard"},
        {"path": "README.md", "layer": "docs", "purpose": "Docs"},
    ]
    # Auth vertical slice
    req_files.extend([
        {"path": "backend/src/main/java/com/app/model/User.java", "layer": "backend_core", "purpose": "User"},
        {"path": "backend/src/main/java/com/app/repository/UserRepository.java", "layer": "backend_core", "purpose": "UserRepo"},
        {"path": "backend/src/main/java/com/app/service/AuthService.java", "layer": "backend_services", "purpose": "AuthSvc"},
        {"path": "backend/src/main/java/com/app/controller/AuthController.java", "layer": "backend_entry", "purpose": "AuthCtrl"},
        {"path": "frontend/src/pages/LoginPage.jsx", "layer": "frontend_ui", "purpose": "Login/Register"},
    ])
    for entity in ("Patient", "Doctor", "Appointment", "Department", "MedicalRecord", "Billing"):
        req_files.extend([
            {"path": f"backend/src/main/java/com/app/model/{entity}.java", "layer": "backend_core", "purpose": entity},
            {"path": f"backend/src/main/java/com/app/repository/{entity}Repository.java", "layer": "backend_core", "purpose": f"{entity}Repo"},
            {"path": f"backend/src/main/java/com/app/service/{entity}Service.java", "layer": "backend_services", "purpose": f"{entity}Svc"},
            {"path": f"backend/src/main/java/com/app/controller/{entity}Controller.java", "layer": "backend_entry", "purpose": f"{entity}Ctrl"},
            {"path": f"frontend/src/pages/{entity}Page.jsx", "layer": "frontend_ui", "purpose": f"{entity} UI"},
        ])
    return {
        "folders": sorted({p["path"].rsplit("/", 1)[0] for p in req_files if "/" in p["path"]}),
        "required_files": req_files,
        "dependencies": {"python": [], "node": ["react", "axios", "vite"]},
        "entry_points": {
            "backend": "backend/src/main/java/com/app/Application.java",
            "frontend": "frontend/src/main.jsx",
        },
        "api_endpoints": [],
        "contracts": [],
    }


def _make_incomplete_54e0da06_bp() -> dict:
    """Reproduces the exact defective 17-file blueprint from hospital-management-system-include."""
    req_files = [
        {"path": "backend/pom.xml", "layer": "backend_core", "purpose": "Maven"},
        {"path": "backend/src/main/resources/application.properties", "layer": "backend_core", "purpose": "SQLite"},
        {"path": "backend/src/main/java/com/app/Application.java", "layer": "backend_entry", "purpose": "Main"},
        {"path": "backend/src/main/java/com/app/model/Patient.java", "layer": "backend_core", "purpose": "Patient"},
        {"path": "backend/src/main/java/com/app/model/Doctor.java", "layer": "backend_core", "purpose": "Orphan Doctor"},
        {"path": "backend/src/main/java/com/app/model/User.java", "layer": "backend_core", "purpose": "User"},
        {"path": "backend/src/main/java/com/app/repository/PatientRepository.java", "layer": "backend_core", "purpose": "PatientRepo"},
        {"path": "backend/src/main/java/com/app/repository/UserRepository.java", "layer": "backend_core", "purpose": "UserRepo"},
        {"path": "backend/src/main/java/com/app/service/DomainService.java", "layer": "backend_services", "purpose": "Service"},
        {"path": "backend/src/main/java/com/app/controller/PatientController.java", "layer": "backend_entry", "purpose": "PatientCtrl"},
        {"path": "backend/src/main/java/com/app/controller/AuthController.java", "layer": "backend_entry", "purpose": "AuthCtrl"},
        {"path": "frontend/package.json", "layer": "frontend_core", "purpose": "Node deps"},
        {"path": "frontend/src/main.jsx", "layer": "frontend_core", "purpose": "Entry"},
        {"path": "frontend/src/services/api.js", "layer": "frontend_core", "purpose": "API"},
        {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "App"},
        {"path": "frontend/src/components/AppView.jsx", "layer": "frontend_ui", "purpose": "View"},
        {"path": "README.md", "layer": "docs", "purpose": "Docs"},
    ]
    return {
        "folders": sorted({p["path"].rsplit("/", 1)[0] for p in req_files if "/" in p["path"]}),
        "required_files": req_files,
        "entry_points": {
            "backend": "backend/src/main/java/com/app/Application.java",
            "frontend": "frontend/src/main.jsx",
        },
        "api_endpoints": [],
        "contracts": [],
    }


def test_exact_eight_feature_hms_prompt_extraction():
    mods = extract_requested_modules(_EXACT_8_FEATURE_HMS_PROMPT)
    tokens = [m["token"] for m in mods]
    assert len(tokens) == len(set(tokens)), f"Duplicate module tokens found: {mods}"
    for expected in (
        "dashboard",
        "patient",
        "doctor",
        "appointment",
        "department",
        "auth",
        "medical",
        "billing",
    ):
        assert expected in tokens, f"Missing '{expected}' in {mods}"
    assert len(mods) == 8, f"Expected exactly 8 modules, got {len(mods)}: {mods}"


def test_numbered_and_bulleted_requirements_with_trailing_punctuation():
    goal = (
        "Build a Clinic App with React, Spring Boot and SQLite.\n"
        "Include:\n"
        "1. Patient management with complete CRUD;\n"
        "2. Doctor management with complete CRUD:\n"
        "- Appointment booking and management.\n"
        "- Department management;\n"
        "* Medical records:\n"
        "• Billing and payment records.\n"
    )
    mods = extract_requested_modules(goal)
    tokens = {m["token"] for m in mods}
    for expected in ("patient", "doctor", "appointment", "department", "medical", "billing"):
        assert expected in tokens, f"Missing '{expected}' in {mods}"


def test_authentication_requirement_extraction_does_not_collide_with_patient():
    goal = (
        "Create a Clinic System with React, Spring Boot and SQLite.\n"
        "1. Patient management with complete CRUD.\n"
        "2. Patient registration and login.\n"
        "3. User authentication and authorization.\n"
    )
    mods = extract_requested_modules(goal)
    tokens = [m["token"] for m in mods]
    assert tokens.count("patient") == 1, f"Patient duplicated: {mods}"
    assert tokens.count("auth") == 1, f"Auth missing or duplicated: {mods}"


def test_invalid_blueprint_rejects_orphan_doctor_and_missing_modules():
    stack = detect_project_stack(_EXACT_8_FEATURE_HMS_PROMPT)
    val = validate_blueprint_for_stack(
        _make_incomplete_54e0da06_bp(), stack, goal=_EXACT_8_FEATURE_HMS_PROMPT
    )
    assert val["valid"] is False
    assert "orphan_models" in val["missing_categories"]
    assert any("doctor.java" in p for p in val["orphan_models"])
    assert "missing_modules" in val["missing_categories"]
    missing_joined = " ".join(val["missing_modules"]).lower()
    for expected in ("appointment", "department", "medical", "billing", "dashboard", "authentication"):
        assert expected in missing_joined, f"Expected '{expected}' in missing_modules={val['missing_modules']}"


def test_corrected_blueprint_passes_validation():
    stack = detect_project_stack(_EXACT_8_FEATURE_HMS_PROMPT)
    val = validate_blueprint_for_stack(
        _make_full_hms_8_module_bp(), stack, goal=_EXACT_8_FEATURE_HMS_PROMPT
    )
    assert val["valid"] is True, f"Expected valid blueprint, got issues: {val['issues']}"
    assert val["missing_modules"] == []
    assert val["incomplete_slices"] == []
    assert val["orphan_models"] == []


@pytest.mark.asyncio
async def test_invalid_blueprint_blocks_generation_and_stops_honestly(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))

    user = User(email="p0bp_block@example.com", full_name="P0 BP", password_hash="x")
    db_session.add(user)
    db_session.commit()

    build_calls = {"n": 0}
    correction_calls = {"n": 0}
    defective_json = json.dumps(_make_incomplete_54e0da06_bp())

    class StubbornIncompletePlanner(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "BLUEPRINT CORRECTION REQUIRED" in p:
                correction_calls["n"] += 1
                # Returns the same incomplete blueprint (orphan Doctor.java + missing modules)
                return ProviderChatResponse(
                    content=f"Still incomplete.\n=== BLUEPRINT_JSON ===\n```json\n{defective_json}\n```",
                    provider=self.name,
                    model_id=model_id,
                )
            if "BLUEPRINT_JSON" in p and not p.startswith("STAGE:"):
                return ProviderChatResponse(
                    content=f"Initial plan.\n=== BLUEPRINT_JSON ===\n```json\n{defective_json}\n```",
                    provider=self.name,
                    model_id=model_id,
                )
            build_calls["n"] += 1
            return ProviderChatResponse(
                content="=== FILE: backend/src/main/java/com/app/Application.java ===\n```java\nclass Application {}\n```\n=== END FILE ===\n",
                provider=self.name,
                model_id=model_id,
            )

    restore_providers.register(StubbornIncompletePlanner("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal=_EXACT_8_FEATURE_HMS_PROMPT,
        generate_assets=False,
    )

    assert correction_calls["n"] >= 1
    assert build_calls["n"] == 0, "Downstream backend/frontend/docs generation must NOT start on invalid blueprint"
    assert res.status == "failed"
    assert len(res.files) == 0

    parent = db_session.query(Task).filter(Task.id == res.goal_task_id).first()
    assert parent.status == "failed"
    assert parent.checkpoint_json["blueprint_validation"]["valid"] is False
    assert "doctor.java" in " ".join(parent.checkpoint_json["blueprint_validation"]["orphan_models"]).lower()

    subtasks = db_session.query(Task).filter(Task.parent_task_id == res.goal_task_id).all()
    plan_sub = next(t for t in subtasks if (t.context_json or {}).get("key") == "plan_project")
    assert plan_sub.checkpoint_json["blueprint_blocked"] is True
    for key in ("build_backend", "build_frontend", "build_docs", "save_verify_project"):
        st = next((t for t in subtasks if (t.context_json or {}).get("key") == key), None)
        if st is not None:
            assert st.status == "failed"


def test_completion_gate_detects_missing_requested_modules_even_when_planned_files_present():
    stack = detect_project_stack(_EXACT_8_FEATURE_HMS_PROMPT)
    incomplete_files = {
        "backend/pom.xml": "<project/>",
        "backend/src/main/resources/application.properties": "spring.datasource.url=jdbc:sqlite:hospital.db",
        "backend/src/main/java/com/app/Application.java": "public class Application {}",
        "backend/src/main/java/com/app/model/Patient.java": "public class Patient {}",
        "backend/src/main/java/com/app/model/Doctor.java": "public class Doctor {}",
        "backend/src/main/java/com/app/repository/PatientRepository.java": "public interface PatientRepository {}",
        "backend/src/main/java/com/app/service/DomainService.java": "public class DomainService {}",
        "backend/src/main/java/com/app/controller/PatientController.java": "public class PatientController {}",
        "frontend/package.json": '{"name":"hms"}',
        "frontend/src/main.jsx": "export default 1;",
        "frontend/src/services/api.js": "export const api = {};",
        "frontend/src/App.jsx": "export default function App() { return null; }",
        "frontend/src/components/AppView.jsx": "export default function AppView() { return null; }",
    }
    # Static verifier might claim PASSED on the 13 planned files
    fake_static_ok_report = {
        "overall_status": "PARTIALLY VERIFIED",
        "passed": True,
        "stages": {"static": "PASSED", "build": "NOT EXECUTED"},
        "issues": [],
        "completeness_summary": {
            "missing_required_files": [],
            "empty_essential_files": [],
            "missing_entrypoints": [],
            "missing_dependencies": [],
        },
    }
    blockers = evaluate_completion_gate(
        fake_static_ok_report,
        goal=_EXACT_8_FEATURE_HMS_PROMPT,
        generated_files=incomplete_files,
        stack=stack,
    )
    assert blockers, "Completion gate must reject missing requested modules even when planned files pass"
    joined = " ".join(blockers).lower()
    assert "appointment" in joined
    assert "department" in joined
    assert "doctor.java" in joined

    req_check = validate_generated_modules(incomplete_files, _EXACT_8_FEATURE_HMS_PROMPT, stack)
    assert req_check["valid"] is False
    assert "missing_modules" in req_check["missing_categories"]
    assert "orphan_models" in req_check["missing_categories"]


@pytest.mark.asyncio
async def test_partial_zip_preserved_as_needs_review_when_requirements_unresolved(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))

    user = User(email="p0bp_partial@example.com", full_name="P0 Partial", password_hash="x")
    db_session.add(user)
    db_session.commit()

    # Build a goal where plan_project returned prose-only (no structured BLUEPRINT_JSON),
    # so code generation runs and produces an incomplete project; completion gate MUST
    # catch missing modules, trigger targeted repair, preserve the partial ZIP as
    # needs_review, and mark the parent task FAILED honestly.
    repair_calls = {"n": 0}

    class IncompleteBuilderProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "repair attempt" in p.lower():
                repair_calls["n"] += 1
                assert "Missing requested modules" in p or "Orphan models" in p
                # Repair still fails to add Appointment/Department/Billing/Medical
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/src/main/java/com/app/model/Doctor.java ===\n"
                        "```java\npackage com.app.model;\npublic class Doctor { private Long id; }\n```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                )
            if "BLUEPRINT_JSON" in p and not p.startswith("STAGE:"):
                return ProviderChatResponse(
                    content="Prose-only plan without JSON blueprint.",
                    provider=self.name,
                    model_id=model_id,
                )
            if "readme.md" in p.lower() and not p.startswith("STAGE:"):
                return ProviderChatResponse(
                    content="=== FILE: README.md ===\n```md\n# HMS\n```\n=== END FILE ===\n",
                    provider=self.name,
                    model_id=model_id,
                )
            if "spring-boot" in p.lower() or "backend" in p.lower()[:120]:
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/pom.xml ===\n```xml\n<project><artifactId>hms</artifactId></project>\n```\n=== END FILE ===\n"
                        "=== FILE: backend/src/main/resources/application.properties ===\n```properties\nspring.datasource.url=jdbc:sqlite:hms.db\n```\n=== END FILE ===\n"
                        "=== FILE: backend/src/main/java/com/app/Application.java ===\n```java\npackage com.app;\npublic class Application {}\n```\n=== END FILE ===\n"
                        "=== FILE: backend/src/main/java/com/app/model/Patient.java ===\n```java\npackage com.app.model;\npublic class Patient { private Long id; }\n```\n=== END FILE ===\n"
                        "=== FILE: backend/src/main/java/com/app/model/Doctor.java ===\n```java\npackage com.app.model;\npublic class Doctor { private Long id; }\n```\n=== END FILE ===\n"
                        "=== FILE: backend/src/main/java/com/app/repository/PatientRepository.java ===\n```java\npackage com.app.repository;\npublic interface PatientRepository {}\n```\n=== END FILE ===\n"
                        "=== FILE: backend/src/main/java/com/app/controller/PatientController.java ===\n```java\npackage com.app.controller;\npublic class PatientController {}\n```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                )
            return ProviderChatResponse(
                content=(
                    '=== FILE: frontend/package.json ===\n```json\n{"name":"hms","dependencies":{"react":"^18.3.1"}}\n```\n=== END FILE ===\n'
                    "=== FILE: frontend/src/main.jsx ===\n```jsx\nimport App from './App.jsx'; export default App;\n```\n=== END FILE ===\n"
                    "=== FILE: frontend/src/services/api.js ===\n```js\nexport const api = {};\n```\n=== END FILE ===\n"
                    "=== FILE: frontend/src/App.jsx ===\n```jsx\nimport AppView from './components/AppView.jsx'; export default function App() { return <AppView />; }\n```\n=== END FILE ===\n"
                    "=== FILE: frontend/src/components/AppView.jsx ===\n```jsx\nexport default function AppView() { return <div>HMS</div>; }\n```\n=== END FILE ===\n"
                ),
                provider=self.name,
                model_id=model_id,
            )

    restore_providers.register(IncompleteBuilderProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal=_EXACT_8_FEATURE_HMS_PROMPT,
        generate_assets=False,
    )

    assert repair_calls["n"] == 1  # Triggered repair, then stopped on fingerprint stagnation
    assert res.status == "needs_review"
    assert res.verification["passed"] is False
    assert res.verification["overall_status"] == "FAILED"
    assert res.verification["requirement_validation"]["valid"] is False
    assert res.verification["completion_blockers"]
    # Partial ZIP is preserved with needs_review status
    assert len(res.files) == 1
    assert res.artifacts[0]["status"] == "needs_review"

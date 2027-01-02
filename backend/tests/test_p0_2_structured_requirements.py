"""P0-2: Structured Requirement Extraction regression tests.

Covers:
1. Natural-language Car Bidding prompt (exact typos included).
2. Numbered HMS prompt (8 modules + separated login/registration/hashing/protected routes).
3. Bullet-list HMS prompt.
4. Login without registration (auth.login only, never auth.register).
5. Login and registration together (both required; Login-only blueprint fails auth.register).
6. CRUD operations (full CRUD vs partial verbs vs global CRUD).
7. Mixed frontend/backend paragraph + list requirements.
8. Empty and ambiguous prompts (never silently treated as zero requirements).
9. Schema validation & bounded LLM correction integration in AutonomousAgentEngine.
"""

import json

import pytest

from app.agent.autonomous import AutonomousAgentEngine
from app.agent.project_builder import (
    ProjectRequirements,
    build_project_plan_prompt,
    detect_project_stack,
    extract_requested_modules,
    extract_structured_requirements,
    parse_requirements_output,
    validate_blueprint_for_stack,
    validate_requirements_structure,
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


_CAR_BIDDING_PROMPT = (
    "create a new project which is known as car beeding project which is based on used car "
    "so create simply a system only frontend in react vite which contain to show as classical "
    "liquid navbar with come home dashboard service about and contact session \n"
    "home page is heavily tarffic with cars it shows complete tour of system in services page "
    "show the system services regarding live bedding with highly experience survey team"
)

_NUMBERED_HMS_PROMPT = """Create a complete Hospital Management System using React + Vite, Java Spring Boot and SQLite.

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
"""

_BULLET_HMS_PROMPT = """Build a Hospital Management System using React + Vite, Spring Boot and SQLite.
Modules:
- Dashboard with analytics
- Patient management (CRUD)
- Doctor management (CRUD)
- Appointment management
- Department management
- User registration and login
- Medical records
- Billing and payment records
"""


def test_car_bidding_natural_language_extraction_and_blueprint_enforcement():
    stack = detect_project_stack(_CAR_BIDDING_PROMPT)
    reqs = extract_structured_requirements(_CAR_BIDDING_PROMPT, stack)

    assert reqs.valid is True
    assert reqs.is_ambiguous is False
    for page in ("home", "dashboard", "services", "about", "contact"):
        assert page in reqs.pages, f"Missing page '{page}' in {reqs.pages}"
    for feat in ("live bidding", "vehicle inspection", "car listings"):
        assert feat in reqs.features, f"Missing feature '{feat}' in {reqs.features}"
    assert "system tour" in reqs.features
    assert any("navbar" in u for u in reqs.ui_requirements)
    assert reqs.auth_capabilities == []

    # Backward-compatible extract_requested_modules must no longer return []
    mods = extract_requested_modules(_CAR_BIDDING_PROMPT)
    assert len(mods) >= 3

    # Old defective 9-file Car Bidding blueprint (only HomePage.jsx) MUST now fail validation
    old_bp = {
        "required_files": [
            {"path": "package.json", "layer": "frontend_core"},
            {"path": "vite.config.js", "layer": "frontend_core"},
            {"path": "index.html", "layer": "frontend_core"},
            {"path": "src/main.jsx", "layer": "frontend_core"},
            {"path": "src/index.css", "layer": "frontend_ui"},
            {"path": "src/components/Navbar.jsx", "layer": "frontend_ui"},
            {"path": "src/pages/HomePage.jsx", "layer": "frontend_ui"},
            {"path": "src/App.jsx", "layer": "frontend_ui"},
            {"path": "README.md", "layer": "docs"},
        ],
        "entry_points": {"frontend": "src/main.jsx"},
    }
    val = validate_blueprint_for_stack(old_bp, stack, goal=_CAR_BIDDING_PROMPT, requirements=reqs)
    assert val["valid"] is False
    assert "missing_pages" in val["missing_categories"]
    for missing in ("dashboard", "services", "about", "contact"):
        assert missing in val["missing_pages"], f"Expected '{missing}' in {val['missing_pages']}"

    # Plan prompt embeds structured requirements block
    plan_prompt = build_project_plan_prompt(_CAR_BIDDING_PROMPT, stack, requirements=reqs)
    assert "STRUCTURED REQUIREMENTS" in plan_prompt
    assert "live bidding" in plan_prompt
    assert "vehicle inspection" in plan_prompt
    assert "car listings" in plan_prompt


def test_numbered_hms_prompt_extracts_all_modules_and_separated_auth():
    stack = detect_project_stack(_NUMBERED_HMS_PROMPT)
    reqs = extract_structured_requirements(_NUMBERED_HMS_PROMPT, stack)

    assert reqs.valid is True
    tokens = set(reqs.module_tokens())
    for expected in ("dashboard", "patient", "doctor", "appointment", "department", "auth", "medical", "billing"):
        assert expected in tokens, f"Missing '{expected}' in {tokens}"

    assert "auth.login" in reqs.auth_capabilities
    assert "auth.register" in reqs.auth_capabilities
    assert "auth.password_hashing" in reqs.auth_capabilities
    assert "auth.protected_routes" in reqs.auth_capabilities

    assert reqs.crud_operations.get("patient") == ["create", "read", "update", "delete"]
    assert reqs.crud_operations.get("doctor") == ["create", "read", "update", "delete"]
    assert "sqlite" in reqs.database_requirements
    assert "persistence" in reqs.database_requirements
    assert "spring-boot" in reqs.backend_requirements
    assert "input validation" in reqs.backend_requirements


def test_bullet_hms_prompt_extraction():
    reqs = extract_structured_requirements(_BULLET_HMS_PROMPT)
    assert reqs.valid is True
    tokens = set(reqs.module_tokens())
    for expected in ("dashboard", "patient", "doctor", "appointment", "department", "auth", "medical", "billing"):
        assert expected in tokens, f"Missing '{expected}' in {tokens}"
    assert "auth.login" in reqs.auth_capabilities
    assert "auth.register" in reqs.auth_capabilities
    assert "statistics" in reqs.features


def test_login_without_registration_separates_auth_capabilities():
    goal = "Create an Inventory app with React, FastAPI and SQLite featuring item management and login without registration."
    stack = detect_project_stack(goal)
    reqs = extract_structured_requirements(goal, stack)
    assert reqs.valid is True
    assert "auth.login" in reqs.auth_capabilities
    assert "auth.register" not in reqs.auth_capabilities
    assert "login" in reqs.pages
    assert "register" not in reqs.pages


def test_login_and_registration_together_fails_login_only_blueprint():
    goal = (
        "Create a Clinic System using React + Vite, Java Spring Boot and SQLite.\n"
        "Include:\n"
        "1. Patient management with complete CRUD.\n"
        "2. Patient registration and login with password hashing and protected routes.\n"
    )
    stack = detect_project_stack(goal)
    reqs = extract_structured_requirements(goal, stack)
    for cap in ("auth.login", "auth.register", "auth.password_hashing", "auth.protected_routes"):
        assert cap in reqs.auth_capabilities

    login_only_bp = {
        "required_files": [
            {"path": "backend/pom.xml", "layer": "backend_core"},
            {"path": "backend/src/main/resources/application.properties", "layer": "backend_core"},
            {"path": "backend/src/main/java/com/app/Application.java", "layer": "backend_entry"},
            {"path": "backend/src/main/java/com/app/model/Patient.java", "layer": "backend_core"},
            {"path": "backend/src/main/java/com/app/repository/PatientRepository.java", "layer": "backend_core"},
            {"path": "backend/src/main/java/com/app/service/PatientService.java", "layer": "backend_services"},
            {"path": "backend/src/main/java/com/app/controller/PatientController.java", "layer": "backend_entry"},
            {"path": "backend/src/main/java/com/app/model/User.java", "layer": "backend_core"},
            {"path": "backend/src/main/java/com/app/repository/UserRepository.java", "layer": "backend_core"},
            {"path": "backend/src/main/java/com/app/controller/AuthController.java", "layer": "backend_entry"},
            {"path": "frontend/package.json", "layer": "frontend_core"},
            {"path": "frontend/src/main.jsx", "layer": "frontend_core"},
            {"path": "frontend/src/services/api.js", "layer": "frontend_core"},
            {"path": "frontend/src/pages/PatientPage.jsx", "layer": "frontend_ui"},
            {"path": "frontend/src/pages/Login.jsx", "layer": "frontend_ui", "purpose": "Login form only"},
            {"path": "frontend/src/App.jsx", "layer": "frontend_ui"},
        ],
        "entry_points": {
            "backend": "backend/src/main/java/com/app/Application.java",
            "frontend": "frontend/src/main.jsx",
        },
    }
    val = validate_blueprint_for_stack(login_only_bp, stack, goal=goal, requirements=reqs)
    assert val["valid"] is False
    assert "missing_auth_capabilities" in val["missing_categories"]
    assert "auth.register" in val["missing_auth_capabilities"]


def test_crud_requirements_full_and_partial():
    goal = (
        "Build a Library app with React and Spring Boot.\n"
        "- Book management with complete CRUD.\n"
        "- Author management to only view and delete authors.\n"
    )
    reqs = extract_structured_requirements(goal)
    assert reqs.crud_operations["book"] == ["create", "read", "update", "delete"]
    assert reqs.crud_operations["author"] == ["read", "delete"]


def test_mixed_frontend_backend_paragraph_and_list_requirements():
    goal = (
        "We need a fullstack real-estate portal using React + Vite, Spring Boot, and PostgreSQL "
        "with a responsive navbar containing home, dashboard, about, and contact pages, "
        "plus user login and registration.\n"
        "Core modules:\n"
        "- Property management with full CRUD\n"
        "- Agent management with REST API and validation\n"
        "Use JWT role-based protected routes and password hashing with bcrypt."
    )
    stack = detect_project_stack(goal)
    reqs = extract_structured_requirements(goal, stack)
    assert reqs.valid is True
    assert set(reqs.module_tokens()) >= {"property", "agent", "dashboard", "auth"}
    assert set(reqs.pages) >= {"home", "dashboard", "about", "contact", "login", "register"}
    assert set(reqs.auth_capabilities) == {
        "auth.login", "auth.register", "auth.password_hashing", "auth.protected_routes",
    }
    assert "postgresql" in reqs.database_requirements
    assert "spring-boot" in reqs.backend_requirements
    assert "input validation" in reqs.backend_requirements


def test_empty_and_ambiguous_prompts_fail_validation():
    for bad in ("", "   ", "build something cool", "make an app"):
        reqs = extract_structured_requirements(bad)
        assert reqs.valid is False, f"Expected invalid for {bad!r}"
        assert reqs.is_ambiguous is True
        assert reqs.validation_issues

    # Schema validation rejects unknown auth capabilities or invalid types
    invalid_schema = validate_requirements_structure({
        "modules": [{"label": "Orders", "token": "order"}],
        "auth_capabilities": ["auth.magic_fake"],
    })
    assert invalid_schema.valid is False
    assert invalid_schema.validation_issues

    # Valid LLM REQUIREMENTS_JSON parses cleanly
    raw_llm = (
        "Here are the requirements:\n=== REQUIREMENTS_JSON ===\n```json\n"
        + json.dumps({
            "modules": [{"label": "Expense Tracker", "token": "expense", "crud_operations": ["create", "read"]}],
            "pages": ["dashboard", "expenses"],
            "features": ["statistics"],
            "auth_capabilities": ["auth.login"],
        })
        + "\n```"
    )
    parsed = parse_requirements_output(raw_llm)
    assert isinstance(parsed, ProjectRequirements)
    assert parsed.valid is True
    assert parsed.module_tokens() == ["expense"]


@pytest.mark.asyncio
async def test_ambiguous_prompt_triggers_bounded_retry_and_blocks_if_still_invalid(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))

    user = User(email="p02_ambig@example.com", full_name="P02 Ambig", password_hash="x")
    db_session.add(user)
    db_session.commit()

    calls = {"req_retry": 0, "build": 0}

    class UnhelpfulProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            content = messages[-1].content
            if "REQUIREMENTS_JSON" in content:
                calls["req_retry"] += 1
                return ProviderChatResponse(
                    content="Sorry, still ambiguous without JSON.",
                    provider=self.name,
                    model_id=model_id,
                )
            calls["build"] += 1
            return ProviderChatResponse(content="Should not build.", provider=self.name, model_id=model_id)

    restore_providers.register(UnhelpfulProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a full-stack React Vite and FastAPI application with everything needed",
        generate_assets=False,
    )

    assert calls["req_retry"] == 1
    assert calls["build"] == 0
    assert res.status == "failed"

    subtasks = db_session.query(Task).filter(Task.parent_task_id == res.goal_task_id).all()
    plan_sub = next(t for t in subtasks if (t.context_json or {}).get("key") == "plan_project")
    assert plan_sub.checkpoint_json.get("requirements_blocked") is True
    assert plan_sub.checkpoint_json["requirements"]["valid"] is False


def test_security_and_validation_clauses_never_require_frontend_modules():
    """Password hashing, input validation, etc. are backend/cross-cutting capabilities, not frontend modules."""
    goal = (
        "Create a login and registration system using React, FastAPI, and SQLite. "
        "Include password hashing, input validation, secure authentication, logout, "
        "and protected dashboard routes."
    )
    stack = detect_project_stack(goal)
    reqs = extract_structured_requirements(goal, stack)
    tokens = reqs.module_tokens()

    assert "auth" in tokens
    assert "dashboard" in tokens
    assert "password" not in tokens
    assert "input" not in tokens
    assert "validation" not in tokens
    assert "auth.login" in reqs.auth_capabilities
    assert "auth.register" in reqs.auth_capabilities
    assert "auth.password_hashing" in reqs.auth_capabilities
    assert "auth.protected_routes" in reqs.auth_capabilities
    assert "input validation" in reqs.backend_requirements

    bp = {
        "project_name": "auth-system",
        "architecture": "fullstack",
        "entry_points": {"backend": "backend/app/main.py", "frontend": "frontend/src/main.jsx"},
        "required_files": [
            {"path": "backend/requirements.txt", "layer": "backend_config", "purpose": "deps"},
            {"path": "backend/app/main.py", "layer": "backend_core", "purpose": "FastAPI entry"},
            {"path": "backend/app/database.py", "layer": "backend_core", "purpose": "SQLite DB"},
            {"path": "backend/app/models/user.py", "layer": "backend_models", "purpose": "User model"},
            {"path": "backend/app/services/auth_service.py", "layer": "backend_services", "purpose": "Password hashing & JWT auth"},
            {"path": "backend/app/routers/auth.py", "layer": "backend_routes", "purpose": "Auth API"},
            {"path": "frontend/package.json", "layer": "frontend_config", "purpose": "deps"},
            {"path": "frontend/index.html", "layer": "frontend_config", "purpose": "html"},
            {"path": "frontend/src/main.jsx", "layer": "frontend_core", "purpose": "entry"},
            {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "routes"},
            {"path": "frontend/src/services/api.js", "layer": "frontend_core", "purpose": "api client"},
            {"path": "frontend/src/pages/LoginPage.jsx", "layer": "frontend_ui", "purpose": "login page"},
            {"path": "frontend/src/pages/RegisterPage.jsx", "layer": "frontend_ui", "purpose": "register page"},
            {"path": "frontend/src/pages/DashboardPage.jsx", "layer": "frontend_ui", "purpose": "protected dashboard"},
            {"path": "frontend/src/components/ProtectedRoute.jsx", "layer": "frontend_ui", "purpose": "route guard"},
            {"path": "README.md", "layer": "docs", "purpose": "docs"},
        ],
    }

    res = validate_blueprint_for_stack(bp, stack, goal=goal, requirements=reqs)
    assert res["valid"] is True, res["issues"]

    # Even if an LLM requirements extractor emits Password Hashing / Input Validation as modules,
    # blueprint validation must never demand matching frontend files.
    from app.agent.project_builder import ModuleRequirement

    llm_reqs = reqs.model_copy(update={
        "modules": list(reqs.modules) + [
            ModuleRequirement(label="Password Hashing", token="password", crud_operations=[], source="llm"),
            ModuleRequirement(label="Input Validation", token="validation", crud_operations=[], source="llm"),
        ]
    })
    res_llm = validate_blueprint_for_stack(bp, stack, goal=goal, requirements=llm_reqs)
    assert res_llm["valid"] is True, res_llm["issues"]


def test_online_exam_modifier_tokens_and_frontend_only_widgets():
    """Modifier words ('multiple-choice') must resolve to the domain noun ('exam'),
    and frontend-only UI widgets ('timer') must never be demanded on the backend."""
    goal = (
        "Create an Online Examination System using React, FastAPI, and SQLite. "
        "Include student login, admin login, question management, multiple-choice exams, "
        "timer, automatic result calculation, and score history."
    )
    stack = detect_project_stack(goal)
    reqs = extract_structured_requirements(goal, stack)
    tokens = reqs.module_tokens()

    assert "exam" in tokens, f"Expected 'exam' token, got {tokens}"
    assert "multiple" not in tokens, f"Modifier token 'multiple' leaked into {tokens}"
    assert "question" in tokens
    assert "score" in tokens
    assert "timer" in tokens

    bp = {
        "project_name": "online-exam-system",
        "architecture": "fullstack",
        "entry_points": {"backend": "backend/app/main.py", "frontend": "frontend/src/main.jsx"},
        "required_files": [
            {"path": "backend/requirements.txt", "layer": "backend_config", "purpose": "deps"},
            {"path": "backend/app/main.py", "layer": "backend_core", "purpose": "entry"},
            {"path": "backend/app/database.py", "layer": "backend_core", "purpose": "sqlite"},
            {"path": "backend/app/models/entities.py", "layer": "backend_models", "purpose": "models"},
            {"path": "backend/app/services/auth_service.py", "layer": "backend_services", "purpose": "auth"},
            {"path": "backend/app/routers/auth.py", "layer": "backend_routes", "purpose": "auth api"},
            {"path": "backend/app/routers/health.py", "layer": "backend_routes", "purpose": "health"},
            {"path": "backend/app/routers/exam.py", "layer": "backend_routes", "purpose": "exam api"},
            {"path": "backend/app/routers/question.py", "layer": "backend_routes", "purpose": "question api"},
            {"path": "backend/app/routers/score.py", "layer": "backend_routes", "purpose": "score api"},
            {"path": "frontend/package.json", "layer": "frontend_config", "purpose": "deps"},
            {"path": "frontend/vite.config.js", "layer": "frontend_config", "purpose": "vite"},
            {"path": "frontend/index.html", "layer": "frontend_config", "purpose": "html"},
            {"path": "frontend/src/main.jsx", "layer": "frontend_core", "purpose": "entry"},
            {"path": "frontend/src/services/api.js", "layer": "frontend_core", "purpose": "api client"},
            {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "routes"},
            {"path": "frontend/src/pages/LoginPage.jsx", "layer": "frontend_ui", "purpose": "login"},
            {"path": "frontend/src/pages/ExamPage.jsx", "layer": "frontend_ui", "purpose": "exam"},
            {"path": "frontend/src/pages/AdminDashboard.jsx", "layer": "frontend_ui", "purpose": "admin"},
            {"path": "frontend/src/pages/ScoreHistory.jsx", "layer": "frontend_ui", "purpose": "scores"},
            {"path": "frontend/src/components/QuestionManager.jsx", "layer": "frontend_ui", "purpose": "questions"},
            {"path": "frontend/src/components/Timer.jsx", "layer": "frontend_ui", "purpose": "countdown timer"},
            {"path": "README.md", "layer": "docs", "purpose": "docs"},
        ],
    }

    val = validate_blueprint_for_stack(bp, stack, goal=goal, requirements=reqs)
    assert val["valid"] is True, val["issues"]

    # Frontend-only widgets must still be enforced on the frontend
    bp_no_timer = {
        **bp,
        "required_files": [f for f in bp["required_files"] if "Timer.jsx" not in f["path"]],
    }
    val_no_timer = validate_blueprint_for_stack(bp_no_timer, stack, goal=goal, requirements=reqs)
    assert val_no_timer["valid"] is False
    assert any("frontend" in iss.lower() and "timer" in iss.lower() for iss in val_no_timer["issues"])

    # Even if an LLM/cached requirements payload emits token='multiple' for 'Multiple Choice Exams',
    # blueprint validation still matches exam.py & ExamPage.jsx.
    from app.agent.project_builder import ModuleRequirement

    legacy_mods = [
        ModuleRequirement(label="Multiple Choice Exams", token="multiple", crud_operations=[], source="llm")
        if m.token == "exam" else m
        for m in reqs.modules
    ]
    legacy_reqs = reqs.model_copy(update={"modules": legacy_mods})
    val_legacy = validate_blueprint_for_stack(bp, stack, goal=goal, requirements=legacy_reqs)
    assert val_legacy["valid"] is True, val_legacy["issues"]

    # Other modifier-prefixed phrases also resolve to their real domain nouns
    other_goal = (
        "Build a platform using React, FastAPI, and SQLite. "
        "Include real-time notifications, automated billing, and online bookings."
    )
    other_tokens = set(extract_structured_requirements(other_goal).module_tokens())
    assert {"notification", "billing", "booking"}.issubset(other_tokens), other_tokens
    assert not ({"real", "automated", "online"} & other_tokens), other_tokens

    # String module normalization from LLM JSON also skips modifier words
    llm_str_req = validate_requirements_structure({
        "modules": ["Multiple Choice Exams", "Countdown Timer", "Real-Time Notifications"],
    })
    assert llm_str_req.valid is True
    assert set(llm_str_req.module_tokens()) == {"exam", "countdown", "notification"}
    # 'Countdown Timer' matches Timer.jsx on frontend without requiring any backend file
    llm_fe_req = validate_requirements_structure({
        "modules": ["Multiple Choice Exams", "Countdown Timer"],
    })
    val_countdown = validate_blueprint_for_stack(bp, stack, goal=goal, requirements=llm_fe_req)
    assert val_countdown["valid"] is True, val_countdown["issues"]


def test_student_enrollment_matches_enrollment_files_and_ignores_planned_metadata():
    """Multi-word modules like 'Student Enrollment' match enrollment.py/EnrollmentPage.jsx,
    and blueprint metadata lines like '- Planned files (25): ...' never become fake modules."""
    goal = (
        "Create a complete Student Course Portal using React + Vite, FastAPI, and SQLite. "
        "Include login, registration, dashboard with statistics, course management, "
        "student enrollment, and progress tracking.\n\n"
        "Approved Blueprint Requirements:\n"
        "- Modules: Authentication, Dashboard, Course, Student Enrollment, Progress Tracking\n"
        "- Planned files (25): backend/requirements.txt, backend/app/main.py\n"
    )
    stack = detect_project_stack(goal)
    reqs = extract_structured_requirements(goal, stack)
    tokens = set(reqs.module_tokens())
    assert "planned" not in tokens, f"Metadata leaked into module tokens: {tokens}"

    bp = {
        "project_name": "student-course-portal",
        "architecture": "fullstack",
        "entry_points": {"backend": "backend/app/main.py", "frontend": "frontend/src/main.jsx"},
        "required_files": [
            {"path": "backend/requirements.txt", "layer": "backend_config", "purpose": "deps"},
            {"path": "backend/app/main.py", "layer": "backend_core", "purpose": "entry"},
            {"path": "backend/app/database.py", "layer": "backend_core", "purpose": "sqlite"},
            {"path": "backend/app/models/entities.py", "layer": "backend_models", "purpose": "models"},
            {"path": "backend/app/services/auth_service.py", "layer": "backend_services", "purpose": "auth"},
            {"path": "backend/app/routers/auth.py", "layer": "backend_routes", "purpose": "auth"},
            {"path": "backend/app/routers/health.py", "layer": "backend_routes", "purpose": "health"},
            {"path": "backend/app/routers/courses.py", "layer": "backend_routes", "purpose": "courses"},
            {"path": "backend/app/routers/enrollment.py", "layer": "backend_routes", "purpose": "enrollment"},
            {"path": "backend/app/routers/progress.py", "layer": "backend_routes", "purpose": "progress"},
            {"path": "frontend/package.json", "layer": "frontend_config", "purpose": "deps"},
            {"path": "frontend/vite.config.js", "layer": "frontend_config", "purpose": "vite"},
            {"path": "frontend/index.html", "layer": "frontend_config", "purpose": "html"},
            {"path": "frontend/src/main.jsx", "layer": "frontend_core", "purpose": "entry"},
            {"path": "frontend/src/services/api.js", "layer": "frontend_core", "purpose": "api"},
            {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "routes"},
            {"path": "frontend/src/pages/LoginPage.jsx", "layer": "frontend_ui", "purpose": "login"},
            {"path": "frontend/src/pages/RegisterPage.jsx", "layer": "frontend_ui", "purpose": "register"},
            {"path": "frontend/src/pages/DashboardPage.jsx", "layer": "frontend_ui", "purpose": "dashboard"},
            {"path": "frontend/src/pages/CoursePage.jsx", "layer": "frontend_ui", "purpose": "courses"},
            {"path": "frontend/src/pages/EnrollmentPage.jsx", "layer": "frontend_ui", "purpose": "enrollment"},
            {"path": "frontend/src/pages/ProgressPage.jsx", "layer": "frontend_ui", "purpose": "progress"},
            {"path": "README.md", "layer": "docs", "purpose": "docs"},
        ],
    }
    val = validate_blueprint_for_stack(bp, stack, goal=goal, requirements=reqs)
    assert val["valid"] is True, val["issues"]


def test_inline_parenthesized_field_list_not_parsed_as_crud_modules():
    goal = (
        "Build a simple full-stack Task Manager app using React + Vite frontend, "
        "FastAPI backend, and SQLite database. Include CRUD for tasks "
        "(title, description, status: todo/in_progress/done, due date) with filter by status. "
        "Include a /api/health endpoint and a clean responsive dashboard UI."
    )
    reqs = extract_structured_requirements(goal)
    tokens = set(reqs.module_tokens())
    assert "task" in tokens, f"Expected 'task' module in {tokens}"
    assert "dashboard" in tokens, f"Expected 'dashboard' module in {tokens}"
    assert "description" not in tokens, f"Field 'description' leaked into modules: {tokens}"
    assert "status" not in tokens, f"Field 'status' leaked into modules: {tokens}"
    assert "title" not in tokens, f"Field 'title' leaked into modules: {tokens}"
    assert reqs.crud_operations.get("task") == ["create", "read", "update", "delete"]

    # Parenthesized CRUD specifiers on real modules must still be preserved
    goal_paren_crud = "Build a Clinic app. Include Patients (create, read, update, delete) and Billing (read-only)."
    reqs_paren = extract_structured_requirements(goal_paren_crud)
    assert reqs_paren.crud_operations.get("patient") == ["create", "read", "update", "delete"]
    assert reqs_paren.crud_operations.get("billing") == ["read"]


def test_design_and_polish_bullets_not_parsed_as_frontend_modules():
    """Design system, UI pattern, and polish requirement bullets must not leak as required modules."""
    from app.agent.project_builder import build_blueprint_correction_prompt

    goal = """Build a modern SaaS Workspace React + Vite app (No Backend, No Database).

Design System:
- Aesthetic: Clean dark/light glassmorphism workspace with subtle gradients and crisp borders
- Typography: Inter for body text and JetBrains Mono for metrics
- Micro-interactions: Smooth hover lifts, active tab indicators, and staggered card reveals

1. Overview Dashboard
- KPI summary cards with trends
- Recent activity timeline

2. Projects Explorer
- Grid / List view toggle
- Rich project cards with thumbnails, tags, avatar stacks, completion bars, and hover quick-actions

3. Settings
- Tabbed interface: Profile, Appearance, Notifications, Billing
- Save confirmation toast notifications

Polish Requirements:
- Include a Cmd/Ctrl+K Command Palette modal for quick navigation and actions
- Include a collapsible sidebar with smooth width transition and tooltips when collapsed
- Include polished empty states when search/filters return no results
"""
    stack = detect_project_stack(goal)
    assert stack["has_frontend"] is True
    assert stack["has_backend"] is False

    reqs = extract_structured_requirements(goal, stack)
    tokens = set(reqs.module_tokens())
    labels = {m.label for m in reqs.modules}

    # Bogus design/UI/polish items must NOT appear
    for bogus in ("aesthetic", "typography", "micro", "interaction", "tabbed", "interface", "action", "shortcut"):
        assert bogus not in tokens, f"Bogus token '{bogus}' leaked into modules: {labels}"

    # Real domain/page sections MUST still be preserved
    assert "dashboard" in tokens, f"Expected 'dashboard' in {tokens}"
    assert "project" in tokens, f"Expected 'project' (Projects Explorer) in {tokens}"
    assert "setting" in tokens, f"Expected 'setting' (Settings) in {tokens}"

    # Even without Projects Explorer, correction prompt for frontend-only app asks for frontend files only
    bp_missing_projects = {
        "required_files": [
            {"path": "package.json", "layer": "frontend_core"},
            {"path": "index.html", "layer": "frontend_core"},
            {"path": "vite.config.js", "layer": "frontend_core"},
            {"path": "src/main.jsx", "layer": "frontend_core"},
            {"path": "src/App.jsx", "layer": "frontend_ui"},
            {"path": "src/pages/Dashboard.jsx", "layer": "frontend_ui"},
            {"path": "src/pages/Settings.jsx", "layer": "frontend_ui"},
            {"path": "README.md", "layer": "docs"},
        ],
        "entry_points": {"frontend": "src/main.jsx"},
    }
    val = validate_blueprint_for_stack(bp_missing_projects, stack, goal=goal, requirements=reqs)
    assert val["valid"] is False
    assert val["missing_modules"] == ["Projects Explorer"], val["issues"]
    corr_prompt = build_blueprint_correction_prompt(goal, stack, bp_missing_projects, val, requirements=reqs)
    assert "add frontend files for EACH" in corr_prompt
    assert "backend + frontend" not in corr_prompt

    # Adding ProjectsExplorer.jsx passes validation cleanly
    bp_complete = {
        **bp_missing_projects,
        "required_files": list(bp_missing_projects["required_files"]) + [
            {"path": "src/pages/ProjectsExplorer.jsx", "layer": "frontend_ui"},
        ],
    }
    val_ok = validate_blueprint_for_stack(bp_complete, stack, goal=goal, requirements=reqs)
    assert val_ok["valid"] is True, val_ok["issues"]


def test_tabbed_interface_and_design_phrases_outside_design_heading():
    """Design/UI descriptors are filtered even when not under a Design System heading."""
    goal = (
        "Build a React + Vite portfolio app (No Backend).\n"
        "- Aesthetic: Minimalist dark UI\n"
        "- Typography: Geist Sans\n"
        "- Micro-interactions: Subtle hover effects\n"
        "- Tabbed interface: Overview, Projects\n"
        "- Projects page with filterable cards\n"
        "- Settings page with preferences\n"
    )
    reqs = extract_structured_requirements(goal)
    tokens = set(reqs.module_tokens())
    for bogus in ("aesthetic", "typography", "micro", "interaction", "tabbed", "interface", "action"):
        assert bogus not in tokens, f"Bogus token '{bogus}' leaked into {tokens}"
    assert {"project", "setting"}.issubset(tokens), tokens


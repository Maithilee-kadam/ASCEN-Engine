"""Regression tests for chat project structure, module coverage, Gradle, negative intent, and rebuild context."""

import json
import re
from unittest.mock import patch

import pytest

from app.agent.orchestrator import AscenAgent
from app.agent.project_builder import (
    build_project_plan_prompt,
    check_frontend_backend_contract,
    detect_project_stack,
    extract_requested_modules,
    get_stack_rules,
    infer_layer_for_path,
    validate_blueprint_for_stack,
)
from app.database.models import Conversation, Message, User
from app.router.classifier import is_full_project_goal
from app.router.omni_router import OmniRouter
from app.schemas.agent import AgentGoalResponse
from tests.conftest import MockAIProvider


def test_negative_and_inspection_prompts_never_trigger_project_generation():
    assert is_full_project_goal(
        "The rebuild is still incomplete. Only 18 files were generated, and most requested modules are missing. "
        "Inspect the project generator's actual rebuild execution and identify why it did not implement the full scope. "
        "Do not generate another project. Do not modify source code yet."
    ) is False
    assert is_full_project_goal(
        "Create a Hospital Management System using React and Spring Boot. Do not generate another project yet."
    ) is False
    assert is_full_project_goal(
        "Inspect the generated hospital-management-system-gradle project and its ZIP."
    ) is False

    # Actual build requests still trigger
    assert is_full_project_goal(
        "Create a complete Hospital Management System using React, Java Spring Boot, Gradle, and PostgreSQL."
    ) is True


def test_implicit_spring_boot_and_gradle_detection_on_rebuild_prompt():
    prompt = (
        "Rebuild the existing Hospital Management System using the root-cause report.\n\n"
        "Implement all requested modules:\n"
        "- Patient Management\n"
        "- Doctor Management\n"
        "- Appointment Management\n"
        "- Department Management\n"
        "- Staff Management\n"
        "- Pharmacy Management\n"
        "- Laboratory Management\n"
        "- Billing Management\n"
        "- Medical Records\n\n"
        "Requirements:\n"
        "1. Use Gradle only. Remove pom.xml.\n"
        "2. Create complete JPA entities, repositories, services and REST controllers for all modules.\n"
        "3. Configure PostgreSQL properly.\n"
        "4. Add React Router and functional navigation for every module."
    )
    stack = detect_project_stack(prompt)
    assert stack["backend"] == "spring-boot"
    assert stack["frontend"] == "react-vite"
    assert stack["is_fullstack"] is True
    assert stack["build_tool"] == "gradle"
    assert stack["build_tool_exclusive"] is True
    assert "postgresql" in stack["databases"]

    # Database-only prompt without Spring/JPA/Gradle signals still stays neutral
    neutral = detect_project_stack("Build a REST API with SQLite")
    assert neutral["backend"] is None
    assert neutral["backend_unspecified"] is True


def test_gradle_plan_prompt_and_stack_rules_exclude_pom_xml():
    prompt = "Create a Hospital Management System using React, Spring Boot, Gradle only, and PostgreSQL."
    stack = detect_project_stack(prompt)
    plan_prompt = build_project_plan_prompt(prompt, stack)
    m = re.search(r"=== BLUEPRINT_JSON ===\s*```json\s*(\{[\s\S]*?\})\s*```", plan_prompt)
    assert m
    bp = json.loads(m.group(1))
    paths = [f["path"] for f in bp["required_files"]]
    assert "backend/build.gradle" in paths
    assert "backend/settings.gradle" in paths
    assert "backend/pom.xml" not in paths

    rules = get_stack_rules(stack, "backend")
    assert "build.gradle" in rules
    assert "DO NOT emit `pom.xml`" in rules


def test_requested_module_extraction_and_blueprint_coverage_validation():
    goal = (
        "Create a complete Hospital Management System using React, Java Spring Boot, Gradle only, and PostgreSQL.\n"
        "Include patient management, doctor management, appointments, departments, staff, pharmacy, "
        "laboratory, medical records, and billing."
    )
    mods = extract_requested_modules(goal)
    tokens = {m["token"] for m in mods}
    for expected in (
        "patient",
        "doctor",
        "appointment",
        "department",
        "staff",
        "pharmacy",
        "laboratory",
        "medical",
        "billing",
    ):
        assert expected in tokens, f"Missing module token {expected!r} in {mods}"

    # Plan prompt must explicitly list the mandatory structured requirements
    stack = detect_project_stack(goal)
    plan_prompt = build_project_plan_prompt(goal, stack)
    assert "MANDATORY STRUCTURED REQUIREMENTS" in plan_prompt
    assert "Pharmacy" in plan_prompt and "Billing" in plan_prompt

    # Incomplete 16-file skeleton (only Patient + pom.xml) must be REJECTED
    skeleton_bp = {
        "folders": ["backend/src/main/java/com/app/model", "frontend/src/components"],
        "required_files": [
            {"path": "backend/pom.xml", "layer": "backend_core", "purpose": "Maven"},
            {"path": "backend/src/main/java/com/app/Application.java", "layer": "backend_entry", "purpose": "Main"},
            {"path": "backend/src/main/java/com/app/model/Patient.java", "layer": "backend_core", "purpose": "Patient"},
            {"path": "backend/src/main/java/com/app/controller/PatientController.java", "layer": "backend_entry", "purpose": "Ctrl"},
            {"path": "frontend/package.json", "layer": "frontend_core", "purpose": "Pkg"},
            {"path": "frontend/src/main.jsx", "layer": "frontend_core", "purpose": "Entry"},
            {"path": "frontend/src/services/api.js", "layer": "frontend_core", "purpose": "API"},
            {"path": "frontend/src/components/PatientView.jsx", "layer": "frontend_ui", "purpose": "UI"},
            {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "App"},
        ],
        "entry_points": {
            "backend": "backend/src/main/java/com/app/Application.java",
            "frontend": "frontend/src/main.jsx",
        },
    }
    val = validate_blueprint_for_stack(skeleton_bp, stack, goal=goal)
    assert val["valid"] is False
    cats = set(val["missing_categories"])
    assert "backend_manifest" in cats  # missing build.gradle
    assert "disallowed_build_file" in cats  # pom.xml forbidden under Gradle only
    assert "backend_services" in cats  # missing service layer
    assert "missing_modules" in cats  # missing Doctor, Appointment, Pharmacy, etc.
    assert len(val["missing_modules"]) >= 7


def test_folder_separation_check_rejects_mixed_root_src():
    stack = detect_project_stack("Build a management system using React and Spring Boot with PostgreSQL")
    mixed_bp = {
        "required_files": [
            {"path": "build.gradle", "layer": "backend_core", "purpose": "Gradle"},
            {"path": "src/main/java/com/app/Application.java", "layer": "backend_entry", "purpose": "Main"},
            {"path": "src/main/java/com/app/service/AppService.java", "layer": "backend_services", "purpose": "Svc"},
            {"path": "package.json", "layer": "frontend_core", "purpose": "Pkg"},
            {"path": "src/main.jsx", "layer": "frontend_core", "purpose": "Entry"},
            {"path": "src/services/api.js", "layer": "frontend_core", "purpose": "API"},
            {"path": "src/pages/Home.jsx", "layer": "frontend_ui", "purpose": "Page"},
            {"path": "src/App.jsx", "layer": "frontend_ui", "purpose": "App"},
        ],
        "entry_points": {
            "backend": "src/main/java/com/app/Application.java",
            "frontend": "src/main.jsx",
        },
    }
    val = validate_blueprint_for_stack(mixed_bp, stack)
    assert val["valid"] is False
    assert "folder_separation" in val["missing_categories"]


def test_infer_layer_for_path_handles_root_src_and_gradle():
    assert infer_layer_for_path("src/services/api.js") == "frontend_core"
    assert infer_layer_for_path("src/pages/DoctorPage.jsx") == "frontend_ui"
    assert infer_layer_for_path("src/main/resources/application.properties") == "backend_core"
    assert infer_layer_for_path("build.gradle") == "backend_core"


def test_api_contract_check_flags_backend_routes_with_zero_frontend_calls():
    stack = detect_project_stack("Build a hospital app with React and Spring Boot")
    files = {
        "backend/src/main/java/com/app/controller/PatientController.java": (
            '@RestController\n@RequestMapping("/api/patients")\n'
            'public class PatientController { @GetMapping public String all() { return "[]"; } }\n'
        ),
        "frontend/src/services/api.js": "export const placeholder = () => null;\n",
    }
    res = check_frontend_backend_contract(files, stack)
    assert res["applicable"] is True
    assert res["passed"] is False
    assert res.get("warning")

    # When neither side defines routes, mark skipped honestly instead of claiming matched=0 passed
    empty = check_frontend_backend_contract(
        {"backend/App.java": "class App {}", "frontend/App.jsx": "export default () => null;"},
        stack,
    )
    assert empty["skipped"] is True
    assert empty["passed"] is True


@pytest.mark.asyncio
async def test_chat_passes_prior_context_on_followup_rebuild_prompt(
    db_session, restore_providers, monkeypatch
):
    from app.agent import autonomous as autonomous_mod

    user = User(email="rebuild-ctx@example.com", full_name="Rebuild", password_hash="x")
    db_session.add(user)
    db_session.commit()
    conv = Conversation(user_id=user.id, title="Hospital App")
    db_session.add(conv)
    db_session.commit()

    db_session.add(
        Message(
            conversation_id=conv.id,
            role="user",
            content="Create a complete Hospital Management System using React, Java Spring Boot, Gradle, and PostgreSQL.",
            status="completed",
            is_active=True,
        )
    )
    db_session.add(
        Message(
            conversation_id=conv.id,
            role="assistant",
            content="Generated skeleton.",
            artifacts=[{
                "type": "project_bundle",
                "files": ["backend/src/main/java/com/app/model/Patient.java", "frontend/src/App.jsx"],
            }],
            status="completed",
            is_active=True,
        )
    )
    db_session.commit()

    captured = {"goal": ""}

    async def fake_run_goal(db, *, user_id, goal, conversation_id=None, generate_assets=False, dry_run=False):
        captured["goal"] = goal
        return AgentGoalResponse(
            goal_task_id="goal-rb-1",
            goal=goal,
            status="completed",
            summary="Rebuilt project.",
            steps=[],
            files=[],
            artifacts=[],
        )

    monkeypatch.setattr(autonomous_mod.autonomous_agent, "run_goal", fake_run_goal)
    restore_providers.register(MockAIProvider("gemini", configured=True))
    orch = AscenAgent(router=OmniRouter(registry=restore_providers))

    res = await orch.handle_user_request(
        db=db_session,
        user_id=user.id,
        conversation=conv,
        prompt="Rebuild the existing Hospital Management System using the root-cause report with React and Gradle.",
        attached_files=[],
        mode="auto",
    )
    assert res.parent_task_id == "goal-rb-1"
    assert "Java Spring Boot" in captured["goal"]
    assert "PostgreSQL" in captured["goal"]
    assert "Patient.java" in captured["goal"]

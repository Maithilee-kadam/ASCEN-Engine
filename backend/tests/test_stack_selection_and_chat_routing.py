"""Tests for stack-matched blueprints, non-Python stack detection, and Chat project-ZIP routing."""

import json
import re
import pytest

from app.agent.orchestrator import AscenAgent
from app.agent.project_builder import (
    build_blueprint_correction_prompt,
    build_project_plan_prompt,
    detect_project_stack,
    validate_blueprint_for_stack,
)
from app.database.models import Conversation, User
from app.router.omni_router import OmniRouter
from app.schemas.agent import AgentGoalResponse
from app.services.file_intent import detect_file_generation_request
from tests.conftest import MockAIProvider


def _extract_example_bp(plan_prompt: str) -> dict:
    m = re.search(r"=== BLUEPRINT_JSON ===\s*```json\s*(\{[\s\S]*?\})\s*```", plan_prompt)
    assert m, "Missing BLUEPRINT_JSON example in plan prompt"
    return json.loads(m.group(1))


def test_seven_stacks_detected_and_blueprints_never_inject_unrequested_python():
    cases = [
        (
            "Build an e-commerce app using React, Node.js, Express, and MongoDB",
            "react-vite",
            "express",
            ["mongodb"],
            "backend/package.json",
            "backend/src/server.js",
            False,
        ),
        (
            "Build a school system using React, Spring Boot, Java, and MySQL",
            "react-vite",
            "spring-boot",
            ["mysql"],
            "backend/pom.xml",
            "backend/src/main/java/com/app/Application.java",
            False,
        ),
        (
            "Build a store using React, PHP, Laravel, and MySQL",
            "react-vite",
            "laravel",
            ["mysql"],
            "backend/composer.json",
            "backend/routes/api.php",
            False,
        ),
        (
            "Build an e-commerce store using React, FastAPI, and SQLite",
            "react-vite",
            "fastapi",
            ["sqlite"],
            "backend/requirements.txt",
            "backend/app/main.py",
            True,
        ),
        (
            "Build a marketplace using React, Go, and PostgreSQL",
            "react-vite",
            "go-http",
            ["postgresql"],
            "backend/go.mod",
            "backend/cmd/server/main.go",
            False,
        ),
        (
            "Build a portfolio website using HTML, CSS, and JavaScript",
            "html-css-js",
            None,
            [],
            "index.html",
            None,
            False,
        ),
        (
            "Build a dashboard frontend application using React and Vite",
            "react-vite",
            None,
            [],
            "package.json",
            None,
            False,
        ),
    ]

    for prompt, exp_fe, exp_be, exp_dbs, exp_file, exp_be_entry, expect_python in cases:
        stack = detect_project_stack(prompt)
        assert stack["frontend"] == exp_fe, f"{prompt}: {stack}"
        assert stack["backend"] == exp_be, f"{prompt}: {stack}"
        assert stack["databases"] == exp_dbs, f"{prompt}: {stack}"

        plan_prompt = build_project_plan_prompt(prompt, stack)
        bp = _extract_example_bp(plan_prompt)
        paths = [f["path"] for f in bp["required_files"]]
        assert exp_file in paths, f"{prompt}: missing {exp_file} in {paths}"

        if exp_be_entry:
            assert bp["entry_points"].get("backend") == exp_be_entry

        if not expect_python:
            assert not any(p.endswith(".py") or "requirements.txt" in p for p in paths), (
                f"Unrequested Python file in {prompt}: {paths}"
            )
            assert bp["dependencies"].get("python") == [], (
                f"Unrequested Python deps in {prompt}: {bp['dependencies']}"
            )
        else:
            assert "fastapi" in bp["dependencies"]["python"]

        # Stack-specific example blueprint must validate cleanly
        val = validate_blueprint_for_stack(bp, stack)
        assert val["valid"] is True, f"{prompt}: {val['issues']}"


def test_database_without_backend_does_not_default_to_fastapi_or_python():
    stack = detect_project_stack("Build a REST API with SQLite")
    assert stack["backend"] is None
    assert stack["backend_unspecified"] is True
    assert stack["databases"] == ["sqlite"]
    bp = _extract_example_bp(build_project_plan_prompt("Build a REST API with SQLite", stack))
    assert not any(p.endswith(".py") or "requirements.txt" in p for p in [f["path"] for f in bp["required_files"]])
    assert bp["dependencies"]["python"] == []

    # Correction prompt for non-Python stack must NOT prescribe requirements.txt / FastAPI
    express_stack = detect_project_stack("Build React + Node.js + Express + MongoDB")
    corr = build_blueprint_correction_prompt(
        "Build app",
        express_stack,
        {"required_files": [{"path": "frontend/src/App.jsx"}]},
        {"issues": ["Missing Express manifest"], "missing_files": [{"path": "backend/package.json"}]},
    )
    assert "do NOT introduce Python/FastAPI" in corr
    assert "requirements.txt" not in corr


@pytest.mark.asyncio
async def test_chat_routes_fullstack_project_zip_to_autonomous_goal_not_template_zip(
    db_session, restore_providers, monkeypatch
):
    from app.agent import autonomous as autonomous_mod

    user = User(email="route-zip@example.com", full_name="Route Zip", password_hash="x")
    db_session.add(user)
    db_session.commit()
    conv = Conversation(user_id=user.id, title="Shop")
    db_session.add(conv)
    db_session.commit()

    goal_called = {"flag": False, "goal": ""}
    file_gen_called = {"flag": False}

    async def fake_run_goal(db, *, user_id, goal, conversation_id=None, generate_assets=False, dry_run=False):
        goal_called["flag"] = True
        goal_called["goal"] = goal
        return AgentGoalResponse(
            goal_task_id="goal-123",
            goal=goal,
            status="completed",
            summary="Generated 23 project files.",
            steps=[],
            files=[],
            artifacts=[{"type": "project_bundle", "filename": "shop.zip", "file_id": "f-1"}],
        )

    async def fake_file_gen(self, **kwargs):
        file_gen_called["flag"] = True
        raise AssertionError("Template file_gen should NOT run for full-stack project ZIP prompt!")

    monkeypatch.setattr(autonomous_mod.autonomous_agent, "run_goal", fake_run_goal)
    monkeypatch.setattr(AscenAgent, "_handle_file_generation", fake_file_gen)

    restore_providers.register(MockAIProvider("gemini", configured=True))
    orch = AscenAgent(router=OmniRouter(registry=restore_providers))

    prompt = (
        "Create a complete E-Commerce Website using React, Node.js, Express, and MongoDB. "
        "Include product search, cart, login, and order management. "
        "Verify the project and provide the completed project ZIP."
    )
    res = await orch.handle_user_request(
        db=db_session,
        user_id=user.id,
        conversation=conv,
        prompt=prompt,
        attached_files=[],
        mode="auto",
    )
    assert goal_called["flag"] is True
    assert file_gen_called["flag"] is False
    assert res.parent_task_id == "goal-123"


def test_file_intent_preserves_pdf_docx_conversation_zip_and_conversion():
    pdf = detect_file_generation_request("Create a PDF report summarizing Q4 revenue")
    assert pdf is not None and ".pdf" in pdf.formats and not pdf.is_project_zip

    docx = detect_file_generation_request("Generate a DOCX project proposal")
    assert docx is not None and ".docx" in docx.formats and not docx.is_project_zip

    conv_zip = detect_file_generation_request("Zip all generated files from this conversation")
    assert conv_zip is not None and conv_zip.is_conversation_zip is True

    conv = detect_file_generation_request("Convert the uploaded CSV file to Excel XLSX")
    assert conv is not None and ".xlsx" in conv.formats and not conv.is_project_zip


def test_go_plus_separator_detected_without_false_positives():
    s = detect_project_stack("Build React + Go + PostgreSQL")
    assert s["frontend"] == "react-vite"
    assert s["backend"] == "go-http"
    assert s["databases"] == ["postgresql"]

    s_neg = detect_project_stack("Build a website and go to the next page with MongoDB")
    assert s_neg["backend"] is None


@pytest.mark.asyncio
async def test_spring_boot_and_go_offline_builds_are_gated_not_executed(tmp_path):
    from app.sandbox.universal_verifier import (
        STATUS_NOT_EXECUTED,
        STATUS_PASSED,
        UniversalVerificationEngine,
    )
    from tests.test_universal_verifier import MockDockerRunner

    runner = MockDockerRunner(available=True)
    eng = UniversalVerificationEngine(runner=runner)

    spring_files = {
        "backend/pom.xml": (
            "<project><parent><groupId>org.springframework.boot</groupId>"
            "<artifactId>spring-boot-starter-parent</artifactId><version>3.2.0</version></parent>"
            "<dependencies><dependency><artifactId>spring-boot-starter-web</artifactId></dependency></dependencies></project>"
        ),
        "backend/src/main/resources/application.properties": "server.port=8080\n",
        "backend/src/main/java/com/app/Application.java": "@SpringBootApplication public class Application {}\n",
        "backend/src/main/java/com/app/config/CorsConfig.java": (
            "package com.app.config;\n"
            "import org.springframework.context.annotation.Configuration;\n"
            "import org.springframework.web.servlet.config.annotation.CorsRegistry;\n"
            "import org.springframework.web.servlet.config.annotation.WebMvcConfigurer;\n"
            "@Configuration\n"
            "public class CorsConfig implements WebMvcConfigurer {\n"
            "  @Override\n"
            "  public void addCorsMappings(CorsRegistry registry) {\n"
            '    registry.addMapping("/api/**").allowedOrigins("http://localhost:5173").allowedMethods("GET","POST","PUT","DELETE");\n'
            "  }\n"
            "}\n"
        ),
        "backend/src/main/java/com/app/StudentController.java": "@RestController public class StudentController {}\n",
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"18","react-dom":"18"},"devDependencies":{"vite":"5"},"scripts":{"build":"vite build"}}',
        "frontend/src/App.jsx": "export default function App() { return <div />; }\n",
    }
    rep = await eng.verify(
        user_id="u1",
        files=spring_files,
        project_name="student-mgmt",
        workspace_dir=tmp_path,
        allow_network=False,
    )
    assert rep["profile"]["backend_frameworks"] == ["spring-boot"]
    assert rep["stages"]["static"] == STATUS_PASSED
    assert rep["stages"]["dependencies"] == STATUS_NOT_EXECUTED
    assert rep["stages"]["build"] == STATUS_NOT_EXECUTED
    assert rep["overall_status"] == "PARTIALLY VERIFIED"
    assert rep["diagnosis"]["primary_category"] == "none"
    assert rep["diagnosis"]["findings"] == []
    assert not any("mvn" in " ".join(c) or "vite" in " ".join(c) for c in runner.commands)


def test_folder_tree_block_in_project_prompt_is_never_executed_as_code():
    from app.sandbox.code_execution_service import detect_code_execution_request

    prompt = (
        "# BUILD A COMPLETE HOSPITAL MANAGEMENT SYSTEM WEBSITE\n"
        "Frontend: React.js, JavaScript (ES6+)\n"
        "Backend: Java 17+, Spring Boot, Gradle, PostgreSQL\n"
        "Run and verify the complete project and provide the downloadable ZIP.\n"
        "```\n"
        "hospital_management_system/\n"
        "│\n"
        "├── backend/\n"
        "│   └── src/\n"
        "└── frontend/\n"
        "```\n"
    )
    intent = detect_code_execution_request(prompt)
    assert intent.should_execute is False

    # Explicit ```js code execution request still executes normally
    js_intent = detect_code_execution_request("Run this code:\n```js\nconsole.log(42);\n```")
    assert js_intent.should_execute is True
    assert js_intent.language == "javascript"



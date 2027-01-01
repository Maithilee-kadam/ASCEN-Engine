"""Regression tests for the comprehensive Chat Project Generation Pipeline fixes."""

import io
import json
import re
import zipfile
from unittest.mock import AsyncMock, patch

import pytest

from app.agent.autonomous import AutonomousAgentEngine
from app.agent.orchestrator import AscenAgent
from app.agent.planner import task_planner
from app.agent.project_builder import (
    MAX_FILES_PER_BATCH,
    _summarize_existing_interfaces,
    build_batch_prompt,
    build_project_plan_prompt,
    check_frontend_backend_contract,
    detect_project_stack,
    parse_multi_file_output_detailed,
    parse_project_blueprint,
    plan_generation_batches,
    render_folder_tree,
    sanitize_relative_project_path,
    validate_blueprint_for_stack,
)
from app.core.exceptions import ValidationError
from app.database.models import Conversation, FileRecord, User
from app.integrations.base import ProviderChatResponse
from app.router.classifier import classify_capability, is_full_project_goal, is_image_generation_request
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import universal_verifier
from app.schemas.agent import AgentGoalResponse
from tests.conftest import MockAIProvider
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


def _extract_example_bp(plan_prompt: str) -> dict:
    m = re.search(r"=== BLUEPRINT_JSON ===\s*```json\s*(\{[\s\S]*?\})\s*```", plan_prompt)
    assert m, "Missing BLUEPRINT_JSON example in plan prompt"
    return json.loads(m.group(1))


def test_natural_project_prompts_and_non_project_guards():
    # Natural app/project requests MUST trigger full-project generation
    for prompt in [
        "create a todo app",
        "build an expense tracker",
        "make a student portal",
        "create a todo app in React",
        "build a Django blog website",
        "build a Flask REST API",
        "create a complete folder structure and code for a notes app",
        "build a Spring Boot and React management system",
    ]:
        assert is_full_project_goal(prompt) is True, f"Should detect project goal: {prompt!r}"

    # Unrelated chat questions & image generation requests MUST NOT trigger project generation
    for prompt in [
        "what is a todo app?",
        "explain how an expense tracker works",
        "generate a beautiful image of a sunset",
        "write a single script in Python to rename files",
        "hi there, how are you?",
    ]:
        assert is_full_project_goal(prompt) is False, f"Should NOT detect project goal: {prompt!r}"

    assert is_image_generation_request("generate a beautiful image of a sunset") is True
    assert classify_capability("what is a todo app?") == "chat"


def test_stack_templates_for_django_flask_fastapi_spring_react_and_ml_rag():
    cases = [
        ("Build a Python FastAPI API", "fastapi", "requirements.txt", "app/main.py"),
        ("Build a Django blog app", "django", "requirements.txt", "manage.py"),
        ("Build a Flask API", "flask", "requirements.txt", "run.py"),
        ("Build a Spring Boot REST API", "spring-boot", "pom.xml", "src/main/java/com/app/Application.java"),
        ("Build an Express REST API", "express", "package.json", "src/server.js"),
        ("Build a React Vite dashboard", None, "package.json", "src/main.jsx"),
        ("Build a RAG PDF Q&A chatbot with Python and LangChain", "fastapi", "requirements.txt", "app/main.py"),
        ("Build a machine learning house price prediction project in Python", None, "requirements.txt", "src/main.py"),
    ]
    for prompt, expected_be, expected_manifest, expected_entry in cases:
        stack = detect_project_stack(prompt)
        if expected_be:
            assert stack["backend"] == expected_be, f"{prompt}: {stack}"
        plan_prompt = build_project_plan_prompt(prompt, stack)
        bp = _extract_example_bp(plan_prompt)
        paths = [f["path"] for f in bp["required_files"]]
        assert expected_manifest in paths, f"{prompt}: missing {expected_manifest} in {paths}"
        assert expected_entry in paths, f"{prompt}: missing {expected_entry} in {paths}"
        val = validate_blueprint_for_stack(bp, stack)
        assert val["valid"] is True, f"{prompt}: {val['issues']}"

    # Full-stack Django + React and Flask + React templates
    for prompt, exp_be, exp_manifest in [
        ("Build a full-stack app using React and Django with PostgreSQL", "django", "backend/requirements.txt"),
        ("Build a full-stack app using React and Flask with SQLite", "flask", "backend/requirements.txt"),
    ]:
        stack = detect_project_stack(prompt)
        assert stack["is_fullstack"] is True and stack["backend"] == exp_be
        bp = _extract_example_bp(build_project_plan_prompt(prompt, stack))
        paths = [f["path"] for f in bp["required_files"]]
        assert exp_manifest in paths and "frontend/package.json" in paths
        assert validate_blueprint_for_stack(bp, stack)["valid"] is True


def test_single_stack_and_large_project_batching():
    # Single-stack project with 16 files across layers must split into multiple batches <= MAX_FILES_PER_BATCH
    req_files = [
        {"path": "requirements.txt", "layer": "config", "purpose": "deps"},
        {"path": ".env.example", "layer": "config", "purpose": "env"},
        {"path": "src/main.py", "layer": "backend_entry", "purpose": "entry"},
        {"path": "tests/test_main.py", "layer": "tests", "purpose": "tests"},
    ] + [
        {"path": f"src/services/svc_{i}.py", "layer": "backend_services", "purpose": f"service {i}"}
        for i in range(12)
    ]
    bp = {"required_files": req_files}
    batches = plan_generation_batches(bp, "project")
    assert len(batches) >= 5
    for b in batches:
        assert len(b["target_files"]) <= MAX_FILES_PER_BATCH
    all_batched = [p for b in batches for p in b["target_files"]]
    assert sorted(all_batched) == sorted(f["path"] for f in req_files)


def test_fullstack_planner_sequences_frontend_after_backend():
    steps = task_planner.build_goal_plan(
        "Create a full-stack school management system using React Vite and Spring Boot with MySQL"
    )
    by_key = {s.key: s for s in steps}
    assert "plan_project" in by_key["build_backend"].depends_on
    assert "plan_project" in by_key["build_frontend"].depends_on
    assert "build_backend" in by_key["build_frontend"].depends_on


def test_writable_extensions_and_sh_security_policy():
    for path in [
        "src/App.vue",
        "src/Widget.svelte",
        "lib/main.dart",
        "prisma/schema.prisma",
        "notebooks/train.ipynb",
        "scripts/analysis.r",
        "config/build.gradle",
        "common/helper.cjs",
        "types/index.mts",
        "Dockerfile",
        "Procfile",
        "Pipfile",
    ]:
        assert sanitize_relative_project_path(path) == path

    # .sh MUST remain forbidden for host-script safety
    with pytest.raises(ValidationError):
        sanitize_relative_project_path("deploy/setup.sh")


def test_malformed_file_output_recovery_and_diagnostics():
    # Fallback formats + duplicate detection + rejected .sh + unclosed trailing fence
    raw = (
        "### src/app.py\n"
        "```python\n"
        "print('hello')\n"
        "```\n\n"
        "**src/utils.py**:\n"
        "```python\n"
        "def add(a, b):\n    return a + b\n"
        "```\n\n"
        "```js filename=\"src/api.js\"\n"
        "export const ping = () => fetch('/api/ping');\n"
        "```\n\n"
        "File: `src/run.sh`\n"
        "```bash\n"
        "echo unsafe\n"
        "```\n\n"
        "### src/broken.py\n"
        "```python\n"
        "def incomplete(x):\n"
        "    return x +"
    )
    parsed = parse_multi_file_output_detailed(raw)
    assert "src/app.py" in parsed.complete_files
    assert "src/utils.py" in parsed.complete_files
    assert "src/api.js" in parsed.complete_files
    assert "src/run.sh" not in parsed.files
    assert any(r["path"] == "src/run.sh" for r in parsed.rejected_files)
    assert "src/broken.py" in parsed.truncated_files
    assert "src/broken.py" not in parsed.complete_files


def test_blueprint_json_trailing_comma_and_unclosed_fence_recovery():
    txt = (
        "Architecture overview.\n"
        "=== BLUEPRINT_JSON ===\n"
        "```json\n"
        "{\n"
        '  "folders": ["app",],\n'
        '  "required_files": [\n'
        '    {"path": "requirements.txt", "layer": "backend_core", "purpose": "deps",},\n'
        '    {"path": "app/main.py", "layer": "backend_entry", "purpose": "entry",},\n'
        "  ],\n"
        '  "dependencies": {"python": ["fastapi",], "node": [],},\n'
        '  "entry_points": {"backend": "app/main.py",},\n'
        "}"
    )
    bp = parse_project_blueprint(txt)
    paths = [f["path"] for f in bp["required_files"]]
    assert paths == ["requirements.txt", "app/main.py"]
    assert bp["entry_points"]["backend"] == "app/main.py"


def test_interface_summary_and_api_contract_checker():
    backend_files = {
        "backend/src/main/java/com/app/controller/TaskController.java": (
            '@RestController\n@RequestMapping("/api/tasks")\n'
            "public class TaskController {\n"
            '  @GetMapping public List<Task> list() { return List.of(); }\n'
            '  @PostMapping public Task create(Task t) { return t; }\n'
            '  @DeleteMapping("/{id}") public void remove(Long id) {}\n'
            "}\n"
        ),
        "backend/app/routers/items.py": (
            "from fastapi import APIRouter\n"
            "router = APIRouter(prefix='/api/items')\n"
            "@router.get('')\n"
            "def list_items(): return []\n"
        ),
        "frontend/src/services/api.js": (
            "export const getTasks = () => fetch('/api/tasks');\n"
            "export const delTask = (id) => fetch(`/api/tasks/${id}`, { method: 'DELETE' });\n"
        ),
    }
    summary = _summarize_existing_interfaces(backend_files)
    assert "GET /api/tasks" in summary
    assert "DELETE /api/tasks/{id}" in summary
    assert "GET /api/items" in summary

    stack = detect_project_stack("Build a task app with React and Spring Boot")
    ok = check_frontend_backend_contract(backend_files, stack)
    assert ok["applicable"] is True and ok["passed"] is True
    assert "/api/tasks" in ok["matched"]

    bad_files = dict(backend_files)
    bad_files["frontend/src/services/api.js"] = "export const bad = () => fetch('/api/nonexistent');\n"
    bad = check_frontend_backend_contract(bad_files, stack)
    assert bad["passed"] is False
    assert "/api/nonexistent" in bad["unmatched_frontend_calls"]


def test_render_folder_tree_matches_packaged_files():
    paths = ["README.md", "backend/app/main.py", "backend/requirements.txt", "frontend/src/App.jsx"]
    tree = render_folder_tree(paths, root_name="todo-app")
    assert tree.startswith("todo-app/")
    for name in ("backend/", "app/", "main.py", "requirements.txt", "frontend/", "src/", "App.jsx", "README.md"):
        assert name in tree


@pytest.mark.asyncio
async def test_chat_routes_project_with_image_attachment_and_zip_to_autonomous_goal(
    db_session, restore_providers, monkeypatch
):
    from app.agent import autonomous as autonomous_mod

    user = User(email="imgproj@example.com", full_name="Img Proj", password_hash="x")
    db_session.add(user)
    db_session.commit()
    conv = Conversation(user_id=user.id, title="UI Project")
    db_session.add(conv)
    db_session.commit()
    img = FileRecord(
        user_id=user.id,
        original_name="mockup.png",
        stored_name="mockup_stored.png",
        mime_type="image/png",
        size_bytes=1234,
        category="upload",
    )
    db_session.add(img)
    db_session.commit()

    captured = {"goal": ""}

    async def fake_run_goal(db, *, user_id, goal, conversation_id=None, generate_assets=False, dry_run=False):
        captured["goal"] = goal
        return AgentGoalResponse(
            goal_task_id="goal-img-1",
            goal=goal,
            status="completed",
            summary="### Project: `todo-app`",
            steps=[],
            files=[],
            artifacts=[{"type": "project_bundle", "filename": "todo-app.zip", "file_id": "f-1"}],
        )

    monkeypatch.setattr(autonomous_mod.autonomous_agent, "run_goal", fake_run_goal)
    restore_providers.register(MockAIProvider("gemini", configured=True))
    orch = AscenAgent(router=OmniRouter(registry=restore_providers))

    with patch("app.services.vision_service.vision_service.analyze_image", new=AsyncMock(return_value="Clean dashboard with sidebar and task table.")):
        res = await orch.handle_user_request(
            db=db_session,
            user_id=user.id,
            conversation=conv,
            prompt="Create a todo app using React and FastAPI matching this screenshot and give me a zip",
            attached_files=[img],
            mode="auto",
        )
    assert res.parent_task_id == "goal-img-1"
    assert "Clean dashboard with sidebar and task table." in captured["goal"]


@pytest.mark.asyncio
async def test_e2e_spring_react_receives_higher_plan_budget_contract_and_tree_summary(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="sr_e2e@example.com", full_name="SR E2E", password_hash="x")
    db_session.add(user)
    db_session.commit()

    observed_max_tokens: dict[str, int] = {}
    frontend_prompts: list[str] = []

    bp = {
        "folders": [
            "backend/src/main/java/com/app/entity",
            "backend/src/main/java/com/app/repository",
            "backend/src/main/java/com/app/service",
            "backend/src/main/java/com/app/controller",
            "backend/src/main/java/com/app/config",
            "backend/src/main/resources",
            "frontend/src/services",
            "frontend/src/components",
        ],
        "required_files": [
            {"path": "backend/pom.xml", "layer": "backend_core", "purpose": "Maven deps"},
            {"path": "backend/src/main/resources/application.properties", "layer": "backend_core", "purpose": "Props"},
            {"path": "backend/src/main/java/com/app/config/CorsConfig.java", "layer": "backend_core", "purpose": "CORS"},
            {"path": "backend/src/main/java/com/app/entity/Expense.java", "layer": "backend_core", "purpose": "Entity"},
            {"path": "backend/src/main/java/com/app/repository/ExpenseRepository.java", "layer": "backend_core", "purpose": "Repo"},
            {"path": "backend/src/main/java/com/app/service/ExpenseService.java", "layer": "backend_services", "purpose": "Service"},
            {"path": "backend/src/main/java/com/app/controller/ExpenseController.java", "layer": "backend_entry", "purpose": "Controller"},
            {"path": "backend/src/main/java/com/app/Application.java", "layer": "backend_entry", "purpose": "Main"},
            {"path": "frontend/package.json", "layer": "frontend_core", "purpose": "Node deps"},
            {"path": "frontend/index.html", "layer": "frontend_core", "purpose": "HTML"},
            {"path": "frontend/src/main.jsx", "layer": "frontend_core", "purpose": "Entry"},
            {"path": "frontend/src/services/api.js", "layer": "frontend_core", "purpose": "API client"},
            {"path": "frontend/src/components/ExpenseList.jsx", "layer": "frontend_ui", "purpose": "List"},
            {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "Root"},
            {"path": "README.md", "layer": "docs", "purpose": "Docs"},
        ],
        "dependencies": {"python": [], "node": ["react", "react-dom", "vite"]},
        "entry_points": {"backend": "backend/src/main/java/com/app/Application.java", "frontend": "frontend/src/main.jsx"},
        "api_endpoints": [{"method": "GET", "path": "/api/expenses"}],
        "contracts": ["Frontend calls GET /api/expenses matching ExpenseController"],
    }

    class FullstackProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "machine-readable json blueprint" in p.lower():
                observed_max_tokens["plan_project"] = max_tokens
                return ProviderChatResponse(
                    content="# Plan\n=== BLUEPRINT_JSON ===\n```json\n" + json.dumps(bp) + "\n```",
                    provider=self.name,
                    model_id=model_id,
                )
            if p.startswith("STAGE: Backend core"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/pom.xml ===\n```xml\n<project><dependencies><dependency><artifactId>spring-boot-starter-web</artifactId></dependency><dependency><artifactId>spring-boot-starter-data-jpa</artifactId></dependency></dependencies></project>\n```\n=== END FILE ===\n"
                        "=== FILE: backend/src/main/resources/application.properties ===\n```properties\nserver.port=8080\nspring.datasource.url=jdbc:h2:mem:expensedb\n```\n=== END FILE ===\n"
                        "=== FILE: backend/src/main/java/com/app/config/CorsConfig.java ===\n```java\n"
                        "package com.app.config;\n"
                        "import org.springframework.context.annotation.Configuration;\n"
                        "import org.springframework.web.servlet.config.annotation.CorsRegistry;\n"
                        "import org.springframework.web.servlet.config.annotation.WebMvcConfigurer;\n"
                        "@Configuration\n"
                        "public class CorsConfig implements WebMvcConfigurer {\n"
                        "    @Override\n"
                        "    public void addCorsMappings(CorsRegistry registry) {\n"
                        '        registry.addMapping("/api/**").allowedOrigins("http://localhost:5173").allowedMethods("GET","POST","PUT","DELETE");\n'
                        "    }\n"
                        "}\n"
                        "```\n=== END FILE ===\n"
                        "=== FILE: backend/src/main/java/com/app/entity/Expense.java ===\n```java\n"
                        "package com.app.entity;\n"
                        "import jakarta.persistence.Entity;\n"
                        "import jakarta.persistence.GeneratedValue;\n"
                        "import jakarta.persistence.Id;\n"
                        "@Entity\n"
                        "public class Expense {\n"
                        "    @Id @GeneratedValue private Long id;\n"
                        "    private String title;\n"
                        "    private Double amount;\n"
                        "    public Long getId() { return id; }\n"
                        "    public void setId(Long id) { this.id = id; }\n"
                        "    public String getTitle() { return title; }\n"
                        "    public void setTitle(String title) { this.title = title; }\n"
                        "    public Double getAmount() { return amount; }\n"
                        "    public void setAmount(Double amount) { this.amount = amount; }\n"
                        "}\n"
                        "```\n=== END FILE ===\n"
                        "=== FILE: backend/src/main/java/com/app/repository/ExpenseRepository.java ===\n```java\n"
                        "package com.app.repository;\n"
                        "import com.app.entity.Expense;\n"
                        "import org.springframework.data.jpa.repository.JpaRepository;\n"
                        "public interface ExpenseRepository extends JpaRepository<Expense, Long> { }\n"
                        "```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                )
            if p.startswith("STAGE: Backend services"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/src/main/java/com/app/service/ExpenseService.java ===\n```java\n"
                        "package com.app.service;\n"
                        "import com.app.entity.Expense;\n"
                        "import com.app.repository.ExpenseRepository;\n"
                        "import java.util.List;\n"
                        "import org.springframework.stereotype.Service;\n"
                        "@Service\n"
                        "public class ExpenseService {\n"
                        "    private final ExpenseRepository expenseRepository;\n"
                        "    public ExpenseService(ExpenseRepository expenseRepository) { this.expenseRepository = expenseRepository; }\n"
                        "    public List<Expense> listAll() { return expenseRepository.findAll(); }\n"
                        "    public Expense getById(Long id) { return expenseRepository.findById(id).orElseThrow(); }\n"
                        "    public Expense create(Expense expense) { return expenseRepository.save(expense); }\n"
                        "    public Expense update(Long id, Expense updated) {\n"
                        "        Expense existing = expenseRepository.findById(id).orElseThrow();\n"
                        "        existing.setTitle(updated.getTitle());\n"
                        "        existing.setAmount(updated.getAmount());\n"
                        "        return expenseRepository.save(existing);\n"
                        "    }\n"
                        "    public void delete(Long id) { expenseRepository.deleteById(id); }\n"
                        "}\n"
                        "```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                )
            if p.startswith("STAGE: Backend routes"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/src/main/java/com/app/controller/ExpenseController.java ===\n```java\n"
                        "package com.app.controller;\n"
                        "import com.app.entity.Expense;\n"
                        "import com.app.service.ExpenseService;\n"
                        "import java.util.List;\n"
                        "import org.springframework.web.bind.annotation.*;\n"
                        "@RestController\n"
                        '@RequestMapping("/api/expenses")\n'
                        "public class ExpenseController {\n"
                        "    private final ExpenseService service;\n"
                        "    public ExpenseController(ExpenseService service) { this.service = service; }\n"
                        "    @GetMapping\n"
                        "    public List<Expense> list() { return service.listAll(); }\n"
                        '    @GetMapping("/{id}")\n'
                        "    public Expense get(@PathVariable Long id) { return service.getById(id); }\n"
                        "    @PostMapping\n"
                        "    public Expense create(@RequestBody Expense expense) { return service.create(expense); }\n"
                        '    @PutMapping("/{id}")\n'
                        "    public Expense update(@PathVariable Long id, @RequestBody Expense expense) { return service.update(id, expense); }\n"
                        '    @DeleteMapping("/{id}")\n'
                        "    public void delete(@PathVariable Long id) { service.delete(id); }\n"
                        "}\n"
                        "```\n=== END FILE ===\n"
                        "=== FILE: backend/src/main/java/com/app/Application.java ===\n```java\n"
                        "package com.app;\n"
                        "import org.springframework.boot.SpringApplication;\n"
                        "import org.springframework.boot.autoconfigure.SpringBootApplication;\n"
                        "@SpringBootApplication\n"
                        "public class Application { public static void main(String[] args) { SpringApplication.run(Application.class, args); } }\n"
                        "```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                )
            if p.startswith("STAGE: Frontend config"):
                frontend_prompts.append(p)
                return ProviderChatResponse(
                    content=(
                        '=== FILE: frontend/package.json ===\n```json\n{"name":"fe","dependencies":{"react":"^18.3.1","react-dom":"^18.3.1"},"devDependencies":{"vite":"^5.0.0"},"scripts":{"build":"vite build"}}\n```\n=== END FILE ===\n'
                        "=== FILE: frontend/index.html ===\n```html\n<html><body><div id='root'></div><script type='module' src='/src/main.jsx'></script></body></html>\n```\n=== END FILE ===\n"
                        "=== FILE: frontend/src/main.jsx ===\n```jsx\nimport React from 'react'; import App from './App.jsx'; export default App;\n```\n=== END FILE ===\n"
                        "=== FILE: frontend/src/services/api.js ===\n```js\n"
                        "export const getExpenses = () => fetch('/api/expenses').then((r) => r.json());\n"
                        "export const createExpense = (data) => fetch('/api/expenses', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }).then((r) => r.json());\n"
                        "export const updateExpense = (id, data) => fetch(`/api/expenses/${id}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }).then((r) => r.json());\n"
                        "export const deleteExpense = (id) => fetch(`/api/expenses/${id}`, { method: 'DELETE' });\n"
                        "```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                )
            if p.startswith("STAGE: Frontend components"):
                frontend_prompts.append(p)
                return ProviderChatResponse(
                    content=(
                        "=== FILE: frontend/src/components/ExpenseList.jsx ===\n```jsx\n"
                        "import React, { useEffect, useState } from 'react';\n"
                        "import { getExpenses, createExpense, updateExpense, deleteExpense } from '../services/api';\n"
                        "export default function ExpenseList() {\n"
                        "  const [items, setItems] = useState([]);\n"
                        "  const [title, setTitle] = useState('');\n"
                        "  const [editingId, setEditingId] = useState(null);\n"
                        "  const [loading, setLoading] = useState(true);\n"
                        "  const [error, setError] = useState('');\n"
                        "  const load = async () => {\n"
                        "    try { setLoading(true); setError(''); setItems(await getExpenses()); }\n"
                        "    catch (e) { setError('Failed to load expenses'); }\n"
                        "    finally { setLoading(false); }\n"
                        "  };\n"
                        "  useEffect(() => { load(); }, []);\n"
                        "  const handleSubmit = async (e) => {\n"
                        "    e.preventDefault();\n"
                        "    if (editingId) { await updateExpense(editingId, { title }); setEditingId(null); }\n"
                        "    else { await createExpense({ title }); }\n"
                        "    setTitle('');\n"
                        "    await load();\n"
                        "  };\n"
                        "  const handleEdit = (item) => { setEditingId(item.id); setTitle(item.title); };\n"
                        "  const handleDelete = async (id) => { await deleteExpense(id); await load(); };\n"
                        "  if (loading) return <p>Loading...</p>;\n"
                        "  if (error) return <p role='alert'>{error}</p>;\n"
                        "  return (\n"
                        "    <div>\n"
                        "      <form onSubmit={handleSubmit}>\n"
                        "        <input value={title} onChange={(e) => setTitle(e.target.value)} placeholder='Title' />\n"
                        "        <button type='submit'>{editingId ? 'Update' : 'Add'}</button>\n"
                        "      </form>\n"
                        "      {items.length === 0 ? <p>No expenses found.</p> : (\n"
                        "        <ul>{items.map((item) => (\n"
                        "          <li key={item.id}>{item.title}\n"
                        "            <button onClick={() => handleEdit(item)}>Edit</button>\n"
                        "            <button onClick={() => handleDelete(item.id)}>Delete</button>\n"
                        "          </li>\n"
                        "        ))}</ul>\n"
                        "      )}\n"
                        "    </div>\n"
                        "  );\n"
                        "}\n"
                        "```\n=== END FILE ===\n"
                        "=== FILE: frontend/src/App.jsx ===\n```jsx\nimport ExpenseList from './components/ExpenseList'; export default function App() { return <ExpenseList />; }\n```\n=== END FILE ===\n"
                    ),
                    provider=self.name,
                    model_id=model_id,
                )
            if "readme.md" in p.lower():
                observed_max_tokens["build_docs"] = max_tokens
                return ProviderChatResponse(
                    content="=== FILE: README.md ===\n```markdown\n# Expense Tracker\nRun backend and frontend.\n```\n=== END FILE ===\n",
                    provider=self.name,
                    model_id=model_id,
                )
            raise AssertionError(f"Unexpected prompt: {p[:120]}")

    restore_providers.register(FullstackProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Build an expense tracker using React and Spring Boot",
        generate_assets=False,
    )
    assert res.status == "completed_unverified", res.summary
    # 1. Higher token budgets applied
    assert observed_max_tokens["plan_project"] >= 4500
    assert observed_max_tokens["build_docs"] >= 3000
    # 2. Frontend actually received real backend endpoints & model fields!
    assert any("GET /api/expenses" in fp and "title" in fp for fp in frontend_prompts)
    # 3. API contract check passed
    assert res.verification["api_contract"]["passed"] is True
    # 4. Final summary displays project name, file count, stack, verification status, download, and folder tree!
    for token in ("### Project:", "**Files Generated:**", "react-vite", "spring-boot", "**Verification Status:**", "#### Folder Structure", "ExpenseController.java", "ExpenseList.jsx", ".zip"):
        assert token in res.summary, f"Missing {token!r} in summary:\n{res.summary}"
    # 5. Packaged ZIP actually contains real implementation files (no empty files)
    bundle = res.artifacts[0]
    from app.security.file_validation import resolve_user_storage_path
    rec = db_session.query(FileRecord).filter(FileRecord.id == bundle["file_id"]).first()
    zip_path = resolve_user_storage_path(user.id, rec.stored_name)
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        assert len(names) == bundle["file_count"]
        for name in names:
            content = zf.read(name).decode("utf-8")
            assert content.strip(), f"Empty file in ZIP: {name}"

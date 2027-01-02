"""Stage 2 regression suite: Generation Output Integrity.

Covers all 8 approved Stage 2 defects:
1. Truncated responses (provider finish_reason & unclosed-fence) run validate_batch_output_quality()
   before staging, strip <slug>/ prefix, record provenance & invalid files, and trigger continuation.
2. Empty, TODO/FIXME/YOUR_CODE_HERE, ellipsis placeholders, and stub files (including .html/.css/.sql
   and test files) are rejected while legitimate short configs, README docs, and minimal classes pass.
3. _strip_section_fences() protects inner triple-backtick literals in non-markdown files and handles
   trailing prose vs code correctly.
4. Headerless (unfenced) FILE blocks without === END FILE === detect syntactically cut-off code.
5. Duplicate === FILE: blocks never replace a complete section with a truncated one; rejected_files
   and duplicate_files are recorded in bounded parse_diagnostics without distorting adaptive batching.
6. _summarize_existing_interfaces() emits an explicit omission indicator when overflowing max_chars
   without dropping higher-priority entries that fit.
7 & 8. run_goal() and resume_goal() share identical non-batched file-staging validation, provenance,
   degradation tracking, and diagnostics for build_docs.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.agent.autonomous import AutonomousAgentEngine
from app.agent.project_builder import (
    _summarize_existing_interfaces,
    parse_multi_file_output,
    parse_multi_file_output_detailed,
)
from app.agent.task_failover import (
    SafeFileStaging,
    TaskFailoverEngine,
    compute_adaptive_batch_size,
    merge_parse_diagnostics,
    model_degradation_tracker,
    validate_batch_output_quality,
)
from app.core.config import get_settings
from app.database.models import ModelConfiguration, Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import universal_verifier
from tests.conftest import MockAIProvider
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


# --- Defect 1: Truncated responses validate quality, strip root prefix & retry stubs ---
@pytest.mark.asyncio
async def test_defect1_provider_truncated_response_validates_quality_and_strips_prefix(
    db_session, restore_providers, tmp_path
):
    user = User(email="s2_d1a@example.com", full_name="S2D1A", password_hash="x")
    db_session.add(user)
    db_session.commit()
    task = Task(
        user_id=user.id,
        title="Build backend",
        description="Notes app",
        task_type="code",
        status="running",
        context_json={"key": "build_backend"},
    )
    db_session.add(task)
    db_session.commit()

    class _TruncWithStub:
        async def generate_chat(self, **_kw):
            return ProviderChatResponse(
                content=(
                    "=== FILE: notes-app/backend/app/config.py ===\n```python\nPORT = 8000\n```\n"
                    "=== FILE: notes-app/backend/app/stub.py ===\n```python\n# TODO implement me\npass\n```\n"
                    "=== FILE: notes-app/backend/app/orders.py ===\n```python\ndef create(x="
                ),
                provider="p1",
                model_id="m1",
                tokens_out=120,
                raw_metadata={"finish_reason": "length", "truncated": True},
            )

    cfgs = [
        SimpleNamespace(provider="p1", model_id="m1", capability="code", tier="free", is_enabled=True, timeout_seconds=30),
    ]
    fake_router = SimpleNamespace(
        registry=SimpleNamespace(get=lambda name: _TruncWithStub()),
        tracker=SimpleNamespace(record=lambda *a, **kw: None),
        _raise_if_none=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no candidates")),
    )
    fake_budget = SimpleNamespace(
        check_and_reserve=lambda *a, **kw: SimpleNamespace(
            reservation_id="r1",
            user_id=user.id,
            task_id=task.id,
            reserved_tokens=500,
            reserved_turns=1,
            effective_max_output_tokens=8000,
        ),
        reconcile_and_release=lambda _res, fn: fn(),
        release_reservation=lambda _res: None,
    )
    engine = TaskFailoverEngine(router=fake_router, budget=fake_budget)
    staging = SafeFileStaging()

    with patch.object(engine, "_select_candidates", return_value=(cfgs, True, False, False)):
        with patch("app.agent.task_failover.mark_dynamic_key_used", lambda *a, **kw: None):
            with patch("app.agent.task_failover.get_active_cooldown", return_value=None):
                with pytest.raises(Exception) as exc_info:
                    await engine.execute_step_with_failover(
                        db=db_session,
                        task_obj=task,
                        parent_task=None,
                        user_id=user.id,
                        capability="code",
                        system_prompt="SYS",
                        user_prompt="STAGE: Core",
                        original_request="Notes",
                        plan_steps=[],
                        completed_subtasks=[],
                        remaining_work=["build_backend"],
                        staging=staging,
                        max_tokens=8000,
                        failover_on_truncation=False,
                        turn_scope="batch:backend_core",
                        strip_root_prefix="notes-app",
                    )

    assert getattr(exc_info.value, "error_code", None) == "truncated_output"
    # Prefix stripped, valid file preserved with provenance, stub & truncated excluded!
    assert list(staging.files.keys()) == ["backend/app/config.py"]
    assert "backend/app/stub.py" not in staging.files
    assert "backend/app/orders.py" not in staging.files
    assert staging.provenance["backend/app/config.py"]["provider"] == "p1"
    assert staging.provenance["backend/app/config.py"]["model_id"] == "m1"
    # Stub recorded in batch_quality_issues for continuation
    qi = task.checkpoint_json.get("batch_quality_issues") or []
    assert qi and any(inv["path"] == "backend/app/stub.py" for inv in qi[-1]["invalid_files"])


@pytest.mark.asyncio
async def test_defect1_unclosed_fence_truncation_in_batched_step_retries_both_stub_and_truncated(
    db_session, restore_providers, tmp_path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="s2_d1b@example.com", full_name="S2D1B", password_hash="x")
    db_session.add(user)
    db_session.commit()

    bp = {
        "folders": ["backend/app"],
        "required_files": [
            {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "deps"},
            {"path": "backend/app/config.py", "layer": "backend_core", "purpose": "cfg"},
            {"path": "backend/app/database.py", "layer": "backend_core", "purpose": "db"},
            {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "entry"},
        ],
        "dependencies": {"python": ["fastapi", "uvicorn", "pydantic-settings"], "node": []},
        "entry_points": {"backend": "backend/app/main.py"},
        "api_endpoints": [],
        "contracts": [],
    }
    bp_plan = "Plan\n=== BLUEPRINT_JSON ===\n```json\n" + json.dumps(bp) + "\n```"
    cont_prompts: list[str] = []

    class TruncThenFixProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "machine-readable json blueprint" in p.lower():
                return ProviderChatResponse(content=bp_plan, provider="gemini", model_id=model_id, tokens_out=200)
            if p.startswith("STAGE: Core modules"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/requirements.txt ===\n```text\nfastapi\nuvicorn\npydantic-settings\n```\n=== END FILE ===\n"
                        "=== FILE: backend/app/config.py ===\n```python\nYOUR_CODE_HERE\n```\n=== END FILE ===\n"
                        "=== FILE: backend/app/database.py ===\n```python\nDB_URL = 'sqlite"
                    ),
                    provider="gemini",
                    model_id=model_id,
                    tokens_out=90,
                    raw_metadata={"finish_reason": "STOP", "truncated": False},
                )
            if "CONTINUATION FOR:" in p:
                cont_prompts.append(p)
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/config.py ===\n```python\nfrom pydantic_settings import BaseSettings\nclass Settings(BaseSettings):\n    app_name: str = 'notes'\n```\n=== END FILE ===\n"
                        "=== FILE: backend/app/database.py ===\n```python\nDB_URL = 'sqlite:///./notes.db'\n```\n=== END FILE ===\n"
                    ),
                    provider="gemini",
                    model_id=model_id,
                    tokens_out=150,
                    raw_metadata={"finish_reason": "STOP", "truncated": False},
                )
            if p.startswith("STAGE: Routes"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/main.py ===\n```python\n"
                        "from fastapi import FastAPI\nfrom app.config import Settings\napp = FastAPI()\n```\n=== END FILE ===\n"
                    ),
                    provider="gemini",
                    model_id=model_id,
                    tokens_out=100,
                )
            return ProviderChatResponse(
                content="=== FILE: README.md ===\n```md\n# Notes\n```\n=== END FILE ===\n",
                provider="gemini",
                model_id=model_id,
                tokens_out=40,
            )

    restore_providers.register(TruncThenFixProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a FastAPI API for notes",
        generate_assets=False,
    )
    assert res.status == "completed_unverified", res.summary
    assert len(cont_prompts) == 1
    assert "backend/app/config.py" in cont_prompts[0]
    assert "backend/app/database.py" in cont_prompts[0]


# --- Defect 2: Expanded placeholder/stub detection without false positives ---
def test_defect2_placeholders_and_stubs_rejected_while_valid_minimal_files_pass():
    bad_files = {
        "backend/app/a.py": "def run():\n    YOUR_CODE_HERE\n",
        "frontend/src/b.js": "export function b() {\n  // ... existing code\n}\n",
        "backend/app/c.py": "def c():\n    # ... rest of logic\n    return 1\n",
        "frontend/src/d.ts": "export const d = () => { /* ... */ };\n",
        "frontend/index.html": "<html><body><!-- TODO: build page --></body></html>\n",
        "frontend/src/styles.css": "/* TODO add styles */\nbody { color: #111; }\n",
        "backend/schema.sql": "-- TODO add tables\n",
        "backend/tests/test_api.py": "def test_ok():\n    # TODO implement\n    pass\n",
        "backend/tests/test_empty.py": "# just a comment\n",
    }
    res = validate_batch_output_quality(bad_files, expected_targets=list(bad_files.keys()))
    assert res["valid"] is False
    assert res["valid_files"] == {}
    assert {x["path"] for x in res["invalid_files"]} == set(bad_files.keys())

    # Legitimate minimal configs, README mentioning TODO, and minimal Pydantic Settings pass!
    good_files = {
        "README.md": "# Demo\nNote: Zero TODO comments remain in source.\n",
        "backend/app/config.py": "from pydantic_settings import BaseSettings\nclass Settings(BaseSettings): pass\n",
        "frontend/postcss.config.js": "export default {};\n",
        "frontend/index.html": "<!doctype html><html><body><div id='root'></div></body></html>\n",
        "backend/schema.sql": "CREATE TABLE notes (id INTEGER PRIMARY KEY, title TEXT);\n",
        "backend/tests/test_ok.py": "def test_ok():\n    assert 1 + 1 == 2\n",
    }
    good_res = validate_batch_output_quality(good_files, expected_targets=list(good_files.keys()))
    assert good_res["valid"] is True, good_res["invalid_files"]


# --- Defect 3: Inner-backtick fence protection in _strip_section_fences() ---
def test_defect3_inner_backticks_do_not_silently_truncate_code():
    # Truncated JS file containing literal standalone ``` inside a template literal
    raw_trunc = (
        "=== FILE: frontend/src/formatter.js ===\n"
        "```js\n"
        "export function wrap(code) {\n"
        "  return `\n"
        "```\n"
        "${code}\n"
        "  `;\n"
        "}\n"
        "export function extra() {\n"
        "  return 42;\n"
    )
    parsed = parse_multi_file_output_detailed(raw_trunc)
    assert "frontend/src/formatter.js" in parsed.truncated_files
    assert "export function extra()" in parsed.files["frontend/src/formatter.js"]
    assert "frontend/src/formatter.js" not in parsed.complete_files

    # Properly closed outer fence preserves full file including inner backticks
    raw_closed = raw_trunc + "```\n=== END FILE ===\n"
    parsed_closed = parse_multi_file_output_detailed(raw_closed)
    assert parsed_closed.truncated_files == []
    assert "frontend/src/formatter.js" in parsed_closed.complete_files
    assert "export function extra()" in parsed_closed.files["frontend/src/formatter.js"]
    # Backward-compatible parse_multi_file_output() preserves dict[str, str] contract
    plain = parse_multi_file_output(raw_closed)
    assert isinstance(plain, dict)
    assert "export function extra()" in plain["frontend/src/formatter.js"]

    # Trailing benign prose after closing fence does not falsely flag truncation
    raw_prose = (
        "=== FILE: frontend/src/util.js ===\n"
        "```js\n"
        "export const add = (a, b) => a + b;\n"
        "```\n"
        "This helper performs simple addition.\n"
    )
    parsed_prose = parse_multi_file_output_detailed(raw_prose)
    assert parsed_prose.truncated_files == []
    assert "This helper" not in parsed_prose.files["frontend/src/util.js"]


# --- Defect 4: Headerless (unfenced) FILE blocks detect truncated syntax ---
def test_defect4_unfenced_file_blocks_detect_truncation():
    raw_cut_py = (
        "=== FILE: backend/app/service.py ===\n"
        "def create_item(name, price=\n"
    )
    parsed_py = parse_multi_file_output_detailed(raw_cut_py)
    assert parsed_py.truncated_files == ["backend/app/service.py"]
    assert parsed_py.complete_files == {}

    raw_cut_js = (
        "=== FILE: frontend/src/api.js ===\n"
        "export function getItems() {\n"
        "  return fetch('/api/items'\n"
    )
    parsed_js = parse_multi_file_output_detailed(raw_cut_js)
    assert parsed_js.truncated_files == ["frontend/src/api.js"]

    # Complete unfenced block WITH === END FILE === passes cleanly
    raw_ok_end = (
        "=== FILE: backend/app/math_util.py ===\n"
        "def add(a, b):\n"
        "    return a + b\n"
        "=== END FILE ===\n"
    )
    assert parse_multi_file_output_detailed(raw_ok_end).truncated_files == []

    # Complete unfenced config/requirements without === END FILE === passes cleanly
    raw_req = "=== FILE: backend/requirements.txt ===\nfastapi\nuvicorn\n"
    assert parse_multi_file_output_detailed(raw_req).truncated_files == []


# --- Defect 5: Duplicate protection & bounded parse_diagnostics isolated from adaptive batching ---
def test_defect5_truncated_duplicate_preserves_complete_and_diagnostics_are_bounded():
    raw = (
        "=== FILE: backend/app/main.py ===\n"
        "```python\n"
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n"
        "```\n"
        "=== FILE: backend/app/main.py ===\n"
        "```python\n"
        "from fastapi import Fast"
    )
    parsed = parse_multi_file_output_detailed(raw)
    assert parsed.duplicate_files == ["backend/app/main.py"]
    assert parsed.truncated_files == []
    assert "backend/app/main.py" in parsed.complete_files
    assert "app = FastAPI()" in parsed.files["backend/app/main.py"]

    # Diagnostics are strictly bounded and do NOT distort compute_adaptive_batch_size()
    diags = []
    for i in range(30):
        diags = merge_parse_diagnostics(
            diags,
            batch_key=f"b{i}",
            rejected_files=[{"path": f"extra_{i}.sh", "reason": "disallowed"}],
            duplicate_files=[f"dup_{i}.py"],
        )
    assert len(diags) == 20
    assert compute_adaptive_batch_size(batch_quality_issues=[]) == 6


# --- Defect 6: Interface summary overflow emits explicit truncation marker ---
def test_defect6_interface_summary_emits_explicit_truncation_marker():
    files = {
        "backend/app/routers/products.py": (
            "from fastapi import APIRouter\n"
            "router = APIRouter(prefix='/api/products')\n"
            "@router.get('')\n"
            "def list_products(): return []\n"
        ),
    }
    for i in range(12):
        files[f"backend/app/utils/helper_{i:02d}.py"] = f"def helper_function_{i:02d}(alpha, beta):\n    return alpha\n"

    tight = _summarize_existing_interfaces(files, max_chars=280)
    assert "backend/app/routers/products.py" in tight
    assert "omitted" in tight

    tiny = _summarize_existing_interfaces(files, max_chars=40)
    tiny_body = tiny.split(":\n", 1)[1].rstrip("\n")
    assert "omitted" in tiny_body
    assert len(tiny_body) <= 40


# --- Defects 7 & 8: run_goal() and resume_goal() share identical build_docs validation & provenance ---
@pytest.mark.asyncio
async def test_defects7_8_run_goal_and_resume_goal_validate_build_docs_identically(
    db_session, restore_providers, tmp_path, monkeypatch
):
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="s2_d78@example.com", full_name="S2D78", password_hash="x")
    db_session.add(user)
    db_session.commit()

    bp = {
        "folders": ["backend/app"],
        "required_files": [
            {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "deps"},
            {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "entry"},
        ],
        "dependencies": {"python": ["fastapi", "uvicorn"], "node": []},
        "entry_points": {"backend": "backend/app/main.py"},
        "api_endpoints": [],
        "contracts": [],
    }
    bp_plan = "Plan\n=== BLUEPRINT_JSON ===\n```json\n" + json.dumps(bp) + "\n```"
    docs_reply = (
        "=== FILE: README.md ===\n```md\n# Notes\n```\n=== END FILE ===\n"
        "=== FILE: backend/app/extra_stub.py ===\n```python\n# TODO implement me\npass\n```\n=== END FILE ===\n"
        "=== FILE: backend/bad.sh ===\n```bash\necho nope\n```\n=== END FILE ===\n"
    )

    class MixedDocsProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "machine-readable json blueprint" in p.lower():
                return ProviderChatResponse(content=bp_plan, provider="gemini", model_id=model_id, tokens_out=200)
            if p.startswith("STAGE:"):
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/requirements.txt ===\n```text\nfastapi\nuvicorn\n```\n=== END FILE ===\n"
                        "=== FILE: backend/app/main.py ===\n```python\nfrom fastapi import FastAPI\napp = FastAPI()\n```\n=== END FILE ===\n"
                    ),
                    provider="gemini",
                    model_id=model_id,
                    tokens_out=100,
                )
            return ProviderChatResponse(
                content=docs_reply,
                provider="cohere",
                model_id="command-a-03-2025",
                tokens_out=80,
            )

    restore_providers.register(MixedDocsProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    model_degradation_tracker.clear()
    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    run_res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a FastAPI API for notes",
        generate_assets=False,
    )
    run_subs = db_session.query(Task).filter(Task.parent_task_id == run_res.goal_task_id).all()
    run_by_key = {(t.context_json or {}).get("key"): t for t in run_subs}
    run_docs_cp = run_by_key["build_docs"].checkpoint_json
    run_pack_cp = run_by_key["save_verify_project"].checkpoint_json

    assert "backend/app/extra_stub.py" not in run_pack_cp["file_provenance"]
    assert run_docs_cp["file_provenance"]["README.md"]["batch_key"] == "build_docs"
    assert run_docs_cp["file_provenance"]["README.md"]["provider"] == "cohere"
    assert run_docs_cp["file_provenance"]["README.md"]["model_id"] == "command-a-03-2025"
    assert run_docs_cp.get("batch_quality_issues")
    assert run_docs_cp.get("parse_diagnostics")
    assert model_degradation_tracker.get_status("cohere", "command-a-03-2025")["recent_failure_count"] >= 1

    # Compare against resume_goal() executing the same build_docs output
    model_degradation_tracker.clear()
    parent_r = Task(
        user_id=user.id,
        title="GoalR",
        description="Create a FastAPI API for notes",
        task_type="reasoning",
        status="failed",
        checkpoint_json={},
    )
    db_session.add(parent_r)
    db_session.commit()
    sub_docs_r = Task(
        user_id=user.id,
        parent_task_id=parent_r.id,
        title="Docs",
        description="Generate README.md",
        task_type="reasoning",
        status="failed",
        context_json={"key": "build_docs"},
    )
    db_session.add(sub_docs_r)
    db_session.commit()

    await engine.resume_goal(db_session, user_id=user.id, goal_task_id=parent_r.id)
    db_session.refresh(sub_docs_r)
    res_docs_cp = sub_docs_r.checkpoint_json

    assert res_docs_cp["file_provenance"]["README.md"]["batch_key"] == run_docs_cp["file_provenance"]["README.md"]["batch_key"]
    assert res_docs_cp["file_provenance"]["README.md"]["provider"] == run_docs_cp["file_provenance"]["README.md"]["provider"]
    assert res_docs_cp["file_provenance"]["README.md"]["model_id"] == run_docs_cp["file_provenance"]["README.md"]["model_id"]
    assert bool(res_docs_cp.get("batch_quality_issues")) == bool(run_docs_cp.get("batch_quality_issues"))
    assert bool(res_docs_cp.get("parse_diagnostics")) == bool(run_docs_cp.get("parse_diagnostics"))
    assert model_degradation_tracker.get_status("cohere", "command-a-03-2025")["recent_failure_count"] >= 1


def test_task_manager_todo_domain_values_not_rejected_as_placeholders():
    valid_domain_files = {
        "backend/app/models/entities.py": (
            "import enum\n"
            "class TaskStatus(str, enum.Enum):\n"
            "    TODO = 'todo'\n"
            "    IN_PROGRESS = 'in_progress'\n"
            "    DONE = 'done'\n"
            "class Task:\n"
            "    status = 'todo'  # todo, in_progress, done\n"
            "    # valid: TODO, IN_PROGRESS, DONE\n"
        ),
        "backend/app/schemas/schemas.py": (
            "from pydantic import BaseModel\n"
            "class TaskCreate(BaseModel):\n"
            "    title: str\n"
            "    status: str = 'todo'\n"
        ),
        "backend/tests/test_api.py": (
            "def test_create_task():\n"
            "    payload = {'title': 'Buy milk', 'status': 'todo'}\n"
            "    assert payload['status'] == 'todo'\n"
        ),
        "frontend/src/index.css": (
            ":root { --status-todo: #f59e0b; }\n"
            ".badge-todo { color: var(--status-todo); }\n"
        ),
        "frontend/src/pages/TaskPage.jsx": (
            "export default function TaskPage() {\n"
            "  const status = 'todo';\n"
            "  return <span data-status={status}>Todo</span>;\n"
            "}\n"
        ),
    }
    res = validate_batch_output_quality(valid_domain_files, expected_targets=list(valid_domain_files.keys()))
    assert res["valid"] is True, res["invalid_files"]
    assert res["invalid_files"] == []

    # Real TODO/FIXME comments must still be rejected
    bad_comment_files = {
        "backend/app/x.py": "def run():\n    # todo: implement later\n    return 1\n",
        "frontend/src/y.js": "export function y() {\n  // FIXME handle error\n}\n",
        "frontend/src/z.css": "/* TODO add spacing */\n.a { display: block; }\n",
    }
    bad_res = validate_batch_output_quality(bad_comment_files, expected_targets=list(bad_comment_files.keys()))
    assert bad_res["valid"] is False
    assert {x["path"] for x in bad_res["invalid_files"]} == set(bad_comment_files.keys())

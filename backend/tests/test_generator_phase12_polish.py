"""Targeted tests for SQLAlchemy init circular-import fix & skipped verification log classification."""

from pathlib import Path

import pytest

from app.agent.project_builder import build_batch_prompt
from app.sandbox.startup_diagnoser import diagnose_verification_report
from app.sandbox.universal_verifier import (
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    UniversalVerificationEngine,
    render_verification_report_markdown,
)
from app.services.project_intelligence import build_import_graph
from tests.test_universal_verifier import MockDockerRunner


def test_batch_prompts_enforce_acyclic_sqlalchemy_model_initialization():
    stack = {
        "slug": "shop",
        "languages": ["python", "javascript"],
        "frontend": "react-vite",
        "backend": "fastapi",
        "databases": ["sqlite"],
        "ai_ml": [],
    }
    bp = {"required_files": [], "folders": [], "dependencies": {"python": [], "node": []}}
    core_prompt = build_batch_prompt(
        "Build shop",
        stack,
        bp,
        {"key": "backend_core", "label": "Backend core", "target_files": ["backend/app/database.py"]},
        existing_files=[],
    )
    assert "database.py" in core_prompt
    assert "do NOT import `app.models`" in core_prompt
    assert "avoid circular imports" in core_prompt

    entry_prompt = build_batch_prompt(
        "Build shop",
        stack,
        bp,
        {"key": "backend_entry", "label": "Backend entry", "target_files": ["backend/app/main.py"]},
        existing_files=["backend/app/database.py", "backend/app/models/entities.py"],
    )
    assert "Base.metadata.create_all(bind=engine)" in entry_prompt
    assert "import all ORM models" in entry_prompt


def test_acyclic_sqlalchemy_fixture_has_no_circular_imports_and_real_cycles_still_detected():
    acyclic_files = {
        "backend/app/config.py": "DATABASE_URL = 'sqlite:///./app.db'\n",
        "backend/app/database.py": (
            "from sqlalchemy import create_engine\n"
            "from sqlalchemy.orm import declarative_base, sessionmaker\n"
            "from app.config import DATABASE_URL\n"
            "engine = create_engine(DATABASE_URL)\n"
            "SessionLocal = sessionmaker(bind=engine)\n"
            "Base = declarative_base()\n"
        ),
        "backend/app/models/entities.py": (
            "from app.database import Base\n"
            "class User(Base): __tablename__ = 'users'\n"
        ),
        "backend/app/main.py": (
            "from fastapi import FastAPI\n"
            "from app.database import Base, engine\n"
            "from app.models import entities  # noqa: F401 - register ORM models before create_all\n"
            "Base.metadata.create_all(bind=engine)\n"
            "app = FastAPI()\n"
        ),
    }
    graph_ok = build_import_graph(acyclic_files)
    assert graph_ok["circular_imports"] == []

    cyclic_files = {
        "backend/app/a.py": "from app.b import B\nclass A: pass\n",
        "backend/app/b.py": "from app.a import A\nclass B: pass\n",
    }
    graph_bad = build_import_graph(cyclic_files)
    assert graph_bad["circular_imports"]
    assert any("backend/app/a.py" in cyc and "backend/app/b.py" in cyc for cyc in graph_bad["circular_imports"])


def test_diagnose_verification_report_skips_dependency_unavailable_and_preserves_real_failures():
    # Skipped dependency-gated stages must NOT be classified as build_failure/runtime_error
    skipped_diag = diagnose_verification_report(
        failed_checks=[],
        execution_logs=[
            {
                "stage": "build",
                "label": "Build JS project (npm in frontend)",
                "status": "skipped_dependencies_unavailable",
                "isolated": False,
                "error_message": "Frontend/Node build skipped because dependencies were not installed.",
            },
            {
                "stage": "runtime",
                "label": "FastAPI application startup check",
                "status": "skipped_dependencies_unavailable",
                "isolated": False,
                "error_message": "Runtime startup check skipped because dependencies were not installed.",
            },
            {
                "stage": "tests",
                "label": "Run pytest",
                "status": "skipped",
                "isolated": False,
                "exit_code": None,
                "error_message": "Tests skipped because dependencies were not installed.",
            },
        ],
        stages={
            "generated": STATUS_PASSED,
            "static": STATUS_PASSED,
            "dependencies": STATUS_NOT_EXECUTED,
            "build": STATUS_NOT_EXECUTED,
            "tests": STATUS_NOT_EXECUTED,
            "runtime": STATUS_NOT_EXECUTED,
        },
    )
    assert skipped_diag["primary_category"] == "none"
    assert skipped_diag["findings"] == []

    # An ambiguous "skipped" entry WITH a non-null exit_code on a non-NOT EXECUTED stage is NOT ignored
    ambig_diag = diagnose_verification_report(
        failed_checks=[],
        execution_logs=[
            {
                "stage": "build",
                "label": "Custom build",
                "status": "skipped",
                "exit_code": 1,
                "stderr": "Unexpected exit",
            }
        ],
        stages={"build": "FAILED"},
    )
    assert len(ambig_diag["findings"]) == 1
    assert ambig_diag["findings"][0]["category"] == "build_failure"

    # Genuine build, dependency/runtime, and test failures stay classified accurately
    real_diag = diagnose_verification_report(
        failed_checks=[],
        execution_logs=[
            {
                "stage": "build",
                "label": "Vite build",
                "status": "failed",
                "exit_code": 1,
                "stderr": "SyntaxError: Unexpected token in App.jsx",
            },
            {
                "stage": "runtime",
                "label": "FastAPI startup",
                "status": "failed",
                "exit_code": 1,
                "stderr": "ModuleNotFoundError: No module named 'fastapi'",
            },
            {
                "stage": "tests",
                "label": "Pytest",
                "status": "failed",
                "exit_code": 1,
                "stderr": "AssertionError: expected 200 got 500",
            },
        ],
        stages={"build": "FAILED", "runtime": "FAILED", "tests": "FAILED"},
    )
    cats = {f["name"]: f["category"] for f in real_diag["findings"]}
    assert cats == {
        "Vite build": "build_failure",
        "FastAPI startup": "dependency_error",
        "Pytest": "test_failure",
    }


@pytest.mark.asyncio
async def test_partially_verified_markdown_report_omits_false_failure_diagnosis(tmp_path: Path):
    files = {
        "backend/requirements.txt": "fastapi\n",
        "backend/app/main.py": "from fastapi import FastAPI\nfrom fastapi.middleware.cors import CORSMiddleware\napp = FastAPI()\napp.add_middleware(CORSMiddleware, allow_origins=['*'])\n",
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"18","react-dom":"18"},"devDependencies":{"vite":"5"},"scripts":{"build":"vite build"}}',
        "frontend/src/App.jsx": "export default function App() { return <div />; }\n",
    }
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=True))
    rep = await eng.verify(
        user_id="u1",
        files=files,
        project_name="clean-partial",
        workspace_dir=tmp_path,
        allow_network=False,
    )
    assert rep["overall_status"] == "PARTIALLY VERIFIED"
    assert rep["stages"]["dependencies"] == STATUS_NOT_EXECUTED
    assert rep["stages"]["build"] == STATUS_NOT_EXECUTED
    assert rep["stages"]["runtime"] == STATUS_NOT_EXECUTED
    assert rep["diagnosis"]["primary_category"] == "none"
    assert rep["diagnosis"]["findings"] == []

    md = render_verification_report_markdown(rep)
    assert "**Overall Status:** PARTIALLY VERIFIED" in md
    assert "- Build: **NOT EXECUTED**" in md
    assert "- Runtime: **NOT EXECUTED**" in md
    assert "## Not Executed Reasons" in md
    assert "## Root-Cause Diagnosis" not in md
    assert "build_failure" not in md
    assert "runtime_error" not in md


def test_diagnose_container_failure_extracts_real_maven_errors_not_trailer():
    from app.sandbox.startup_diagnoser import diagnose_container_failure

    mvn_log = (
        "[INFO] Compiling 6 source files\n"
        "[ERROR] COMPILATION ERROR :\n"
        "[ERROR] /workspace/backend/src/main/java/com/app/service/HospitalService.java:[37,27] cannot find symbol\n"
        "[ERROR]   symbol:   method getAge()\n"
        "[ERROR]   location: variable patientDetails of type com.app.model.Patient\n"
        "[INFO] BUILD FAILURE\n"
        "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-compiler-plugin:3.11.0:compile\n"
        "[ERROR] To see the full stack trace of the errors, re-run Maven with the -e switch.\n"
        "[ERROR] Re-run Maven using the -X switch to enable full debug logging.\n"
        "[ERROR] For more information about the errors and possible solutions, please read the following articles:\n"
        "[ERROR] [Help 1] http://cwiki.apache.org/confluence/display/MAVEN/MojoFailureException\n"
    )
    diag = diagnose_container_failure(mvn_log, exit_code="1")
    assert diag["category"] == "syntax_or_build_error"
    assert "cannot find symbol" in diag["summary"]
    assert "getAge()" in diag["summary"]
    assert "re-run Maven using the -X switch" not in diag["summary"]
    assert "cwiki.apache.org" not in diag["summary"]


def test_diagnose_container_failure_distinguishes_import_path_mismatch_from_missing_dep():
    from app.sandbox.startup_diagnoser import diagnose_container_failure

    tb_local = (
        "Traceback (most recent call last):\n"
        '  File "/workspace/backend/app/main.py", line 3, in <module>\n'
        "    from backend.app.database import engine, Base\n"
        "ModuleNotFoundError: No module named 'backend'\n"
    )
    diag = diagnose_container_failure(tb_local, exit_code="1")
    assert diag["category"] == "import_path_mismatch"
    assert diag["auto_recoverable"] is False
    assert "from app" in diag["recommended_action"]

    tb_pkg = (
        "Traceback (most recent call last):\n"
        '  File "/workspace/backend/app/main.py", line 1, in <module>\n'
        "    from fastapi import FastAPI\n"
        "ModuleNotFoundError: No module named 'fastapi'\n"
    )
    diag_pkg = diagnose_container_failure(tb_pkg, exit_code="1")
    assert diag_pkg["category"] == "missing_dependency"
    assert diag_pkg["auto_recoverable"] is True


def test_verifier_flags_service_root_prefixed_python_imports():
    from app.sandbox.universal_verifier import _find_unresolved_python_local_imports

    files = {
        "backend/requirements.txt": "fastapi\nuvicorn\n",
        "backend/app/__init__.py": "",
        "backend/app/database.py": "from app.config import get_settings\nBase = object\n",
        "backend/app/config.py": "def get_settings(): return None\n",
        "backend/app/main.py": (
            "from fastapi import FastAPI\n"
            "from backend.app.database import Base\n"
            "import backend.app.config\n"
            "app = FastAPI()\n"
        ),
    }
    issues = _find_unresolved_python_local_imports(files)
    assert any("backend.app.database" in i and "app.database" in i for i in issues)
    assert any("backend.app.config" in i and "app.config" in i for i in issues)

    # Valid root-level src/ package (manifest at repo root, not inside src/) must still pass
    root_src_files = {
        "requirements.txt": "fastapi\nuvicorn\n",
        "src/__init__.py": "",
        "src/utils.py": "VALUE = 1\n",
        "src/main.py": "from src.utils import VALUE\n",
    }
    assert _find_unresolved_python_local_imports(root_src_files) == []


def test_fastapi_prompts_forbid_backend_app_import_prefix():
    from app.agent.project_builder import build_batch_prompt, get_stack_rules

    stack = {
        "slug": "student-portal",
        "languages": ["python", "javascript"],
        "frontend": "react-vite",
        "backend": "fastapi",
        "databases": ["sqlite"],
        "ai_ml": [],
    }
    rules = get_stack_rules(stack, "backend")
    assert "NEVER use `from backend.app...`" in rules

    bp = {"required_files": [], "folders": [], "dependencies": {"python": [], "node": []}}
    for key in ("backend_core", "backend_services", "backend_entry"):
        prompt = build_batch_prompt(
            "Build student portal",
            stack,
            bp,
            {"key": key, "label": key, "target_files": ["backend/app/main.py"]},
            existing_files=["backend/app/database.py"],
        )
        assert "backend.app" in prompt
        assert "from app." in prompt


def test_summarize_existing_interfaces_includes_python_module_vars():
    from app.agent.project_builder import _summarize_existing_interfaces

    summary = _summarize_existing_interfaces({
        "backend/app/database.py": (
            "Base = object\n"
            "_engine = None\n"
            "def get_engine(): return _engine\n"
        ),
    })
    assert "vars=[" in summary
    assert "_engine" in summary
    assert "Base" in summary
    assert "defs=[get_engine]" in summary


def test_inject_ui_starter_files_adds_missing_tailwind_and_postcss_configs():
    from app.agent.ui_design_system import inject_ui_starter_files

    files = {
        "frontend/package.json": '{"type": "module", "devDependencies": {"tailwindcss": "^3.4.1"}}',
        "frontend/src/index.css": "@tailwind base;\n@tailwind components;\n@tailwind utilities;\n",
        "frontend/src/main.jsx": "import './index.css';\n",
    }
    out = inject_ui_starter_files(files, "Build dashboard", {"frontend": "react-vite"}, fetch_official=False)
    assert "frontend/tailwind.config.js" in out
    assert "frontend/postcss.config.js" in out
    assert "export default" in out["frontend/tailwind.config.js"]
    assert "export default" in out["frontend/postcss.config.js"]

    # Existing custom config must not be overwritten
    files_with_cfg = dict(files, **{"frontend/tailwind.config.js": "export default { custom: true };\n"})
    out2 = inject_ui_starter_files(files_with_cfg, "Build dashboard", {"frontend": "react-vite"}, fetch_official=False)
    assert out2["frontend/tailwind.config.js"] == "export default { custom: true };\n"


def test_build_api_map_links_multiple_template_vars_in_same_file():
    from app.services.project_intelligence import build_api_map

    files = {
        "backend/app/routers/course.py": (
            "router = APIRouter(prefix='/courses')\n"
            "@router.put('/{course_id}')\n"
            "def update_course(course_id: int): pass\n"
            "@router.delete('/{course_id}')\n"
            "def delete_course(course_id: int): pass\n"
        ),
        "frontend/src/pages/CoursePage.jsx": (
            "await axios.put(`/api/courses/${editingId}`, formData);\n"
            "await axios.delete(`/api/courses/${id}`);\n"
        ),
    }
    api_map = build_api_map(files)
    linked_paths = {lnk["frontend_path"] for lnk in api_map["links"]}
    assert "/api/courses/${editingId}" in linked_paths
    assert "/api/courses/${id}" in linked_paths


def test_auth_and_crud_checks_recognize_app_context_and_editing_id():
    from app.agent.project_builder import (
        ModuleRequirement,
        ProjectRequirements,
        validate_frontend_runtime_and_styling,
        validate_functional_requirements,
    )

    files = {
        "backend/app/routers/auth.py": (
            "router = APIRouter(prefix='/api/auth')\n"
            "@router.post('/login')\ndef login(): pass\n"
            "@router.post('/register')\ndef register(): pass\n"
        ),
        "backend/app/models/course.py": "class Course: pass\n",
        "backend/app/routers/course.py": (
            "router = APIRouter(prefix='/api/courses')\n"
            "@router.get('/')\ndef list_courses(): pass\n"
            "@router.post('/')\ndef create_course(): pass\n"
            "@router.put('/{id}')\ndef update_course(id: int): pass\n"
            "@router.delete('/{id}')\ndef delete_course(id: int): pass\n"
        ),
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0", "axios": "^1.6.0"}}',
        "frontend/src/main.jsx": "import './index.css';\n",
        "frontend/src/index.css": "body {}\n",
        "frontend/src/App.jsx": "<Routes></Routes>",
        "frontend/src/contexts/AppContext.jsx": (
            "const AppContext = createContext();\n"
            "const login = () => axios.post('/api/auth/login', {});\n"
            "const register = () => axios.post('/api/auth/register', {});\n"
        ),
        "frontend/src/pages/LoginPage.jsx": "const { login } = useApp(); login();",
        "frontend/src/pages/RegisterPage.jsx": "const { register } = useApp(); register();",
        "frontend/src/pages/CoursePage.jsx": (
            "const [editingId, setEditingId] = useState(null);\n"
            "const [loading, setLoading] = useState(false);\n"
            "const [error, setError] = useState(null);\n"
            "const handleSave = async (e) => { e.preventDefault(); "
            "if (editingId) await axios.put(`/api/courses/${editingId}`, {}); "
            "else await axios.post('/api/courses/', {}); };\n"
            "const handleDelete = (id) => axios.delete(`/api/courses/${id}`);\n"
            "return (<form onSubmit={handleSave}><button>Edit</button></form>);\n"
        ),
    }

    fe_res = validate_frontend_runtime_and_styling(files)
    by_name = {c["check"]: c for c in fe_res["results"]}
    assert by_name["auth_ui_login_api"]["status"] == "PASS"

    reqs = ProjectRequirements(
        modules=[ModuleRequirement(label="Course", token="course", crud_operations=["create", "read", "update", "delete"])],
        auth_capabilities=["auth.login", "auth.register"],
    )
    mod_res = validate_functional_requirements(
        files,
        "Build student course portal with auth and course CRUD",
        {"backend": "fastapi", "frontend": "react-vite"},
        requirements=reqs,
    )
    failed_checks = {r["check"] for r in mod_res["results"] if r["status"] == "FAIL"}
    assert "auth.login.frontend" not in failed_checks
    assert "auth.register.frontend" not in failed_checks
    assert "frontend.crud.update" not in failed_checks

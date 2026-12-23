import pytest
from app.core.exceptions import NotFoundError, ValidationError
from app.services.project_intelligence import build_api_map, build_import_graph, slice_file_lines
from app.services.workspace_service import workspace_service


def _create_sample_fullstack_workspace(db_session, tmp_path, monkeypatch, user_id: str = "u-m2"):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    entries = [
        ("school/backend/requirements.txt", b"fastapi\nsqlalchemy\n"),
        ("school/backend/app/main.py", b"from app.api import students\nfrom app.services.student_service import list_students\n"),
        ("school/backend/app/models.py", b"class Student(Base):\n    __tablename__ = 'students'\n"),
        ("school/backend/app/services/student_service.py", b"from app.models import Student\ndef list_students():\n    return []\n"),
        ("school/backend/app/api/students.py", b"from fastapi import APIRouter\nfrom app.services.student_service import list_students\nrouter = APIRouter(prefix='/api/students')\n@router.get('')\ndef get_students():\n    return list_students()\n@router.get('/{student_id}')\ndef get_one(student_id: str):\n    return {}\n"),
        ("school/backend/app/cycle_a.py", b"from app.cycle_b import helper_b\ndef helper_a():\n    return helper_b()\n"),
        ("school/backend/app/cycle_b.py", b"from app.cycle_a import helper_a\ndef helper_b():\n    return helper_a()\n"),
        ("school/backend/app/broken_imp.py", b"from app.does_not_exist import ghost\n"),
        ("school/backend/app/config_notes.py", b"API_KEY = 'AIzaSyFakeSecretValue12345678901234'\n"),
        ("school/backend/.env", b"SECRET_KEY=supersecret\n"),
        ("school/frontend/package.json", b'{"dependencies":{"react":"^18.3.1","vite":"^6.0.0"}}\n'),
        ("school/frontend/src/api.js", b"export const fetchStudents = () => fetch('/api/students');\nexport const fetchOne = (id) => fetch(`/api/students/${id}`);\n"),
        ("school/frontend/src/pages/StudentsPage.jsx", b"import { fetchStudents } from '../api';\nimport { missingThing } from './MissingComponent';\nexport default function StudentsPage() { return null; }\n"),
        ("school/frontend/src/components/StudentCard.jsx", b"export function StudentCard() { return null; }\n"),
        ("school/spring/StudentController.java", b"import org.springframework.web.bind.annotation.*;\n@RestController\n@RequestMapping(\"/api/v2/students\")\npublic class StudentController { @GetMapping(\"/all\") public void list() {} }\n@Entity\npublic class StudentEntity {}\n"),
        ("school/flask_app/app.py", b"from flask import Flask\napp = Flask(__name__)\n@app.route('/api/courses', methods=['GET', 'POST'])\ndef courses(): return []\n"),
    ]
    return workspace_service.ingest_folder_entries(db_session, user_id=user_id, entries=entries, name="school")


def test_m2_import_graph_cycles_and_missing_imports():
    files = {
        "backend/app/a.py": "from app.b import B\n",
        "backend/app/b.py": "from app.a import A\n",
        "backend/app/c.py": "from app.missing_mod import X\n",
        "frontend/src/App.jsx": "import Home from './pages/Home';\nimport Ghost from './Nope';\n",
        "frontend/src/pages/Home.jsx": "export default function Home() {}\n",
    }
    graph = build_import_graph(files)
    assert "backend/app/b.py" in graph["imports"]["backend/app/a.py"]
    assert "backend/app/a.py" in graph["imported_by"]["backend/app/b.py"]
    assert "frontend/src/pages/Home.jsx" in graph["imports"]["frontend/src/App.jsx"]
    assert "app.missing_mod" in graph["missing_imports"]["backend/app/c.py"]
    assert "./Nope" in graph["missing_imports"]["frontend/src/App.jsx"]
    assert any("backend/app/a.py" in c and "backend/app/b.py" in c for c in graph["circular_imports"])


def test_m2_api_map_fastapi_flask_spring_react_and_links():
    files = {
        "backend/app/api/items.py": "router = APIRouter(prefix='/api/items')\n@router.get('')\ndef list_items(): pass\n",
        "flask_svc/app.py": "@app.route('/api/health', methods=['GET'])\ndef h(): pass\n",
        "spring/OrderController.java": "@RequestMapping(\"/api/orders\")\nclass OrderController { @PostMapping(\"/create\") void c(){} }\n@Entity\nclass Order {}\n",
        "backend/app/models.py": "class Item(Base): pass\n",
        "frontend/src/api.js": "export const getItems = () => fetch('/api/items');\n",
        "frontend/src/pages/ItemsPage.jsx": "export default function ItemsPage() { return null; }\n",
    }
    amap = build_api_map(files)
    paths = {(e["framework"], e["method"], e["path"]) for e in amap["endpoints"]}
    assert ("fastapi", "GET", "/api/items") in paths
    assert ("flask", "GET", "/api/health") in paths
    assert ("spring-boot", "POST", "/api/orders/create") in paths
    assert any(m["name"] == "Item" for m in amap["database_models"])
    assert any(m["name"] == "Order" for m in amap["database_models"])
    assert any(c["kind"] == "page" and "ItemsPage" in c["components"] for c in amap["react_components"])
    assert any(l["frontend_file"] == "frontend/src/api.js" and l["backend_file"] == "backend/app/api/items.py" for l in amap["links"])


def test_m2_workspace_summary_retrieval_search_range_redaction_and_reindex(db_session, tmp_path, monkeypatch):
    ws = _create_sample_fullstack_workspace(db_session, tmp_path, monkeypatch)

    # .env MUST be excluded automatically
    excluded_paths = {e["path"] for e in (ws.excluded_files_json or [])}
    assert "backend/.env" in excluded_paths

    summary = workspace_service.get_project_summary(ws)
    assert summary["api_endpoint_count"] >= 4
    assert summary["db_model_count"] >= 2
    assert summary["circular_import_count"] >= 1
    assert summary["missing_import_file_count"] >= 2
    assert "backend/app/main.py" in summary["entry_points"]
    assert "students.py" in summary["tree"]
    assert "api/" in summary["tree"]

    # List files safely
    py_files = workspace_service.list_workspace_files(ws, subdir="backend", pattern="*.py")
    assert any(f["path"] == "backend/app/api/students.py" for f in py_files)
    assert all(f["path"].startswith("backend/") for f in py_files)
    with pytest.raises(ValidationError):
        workspace_service.list_workspace_files(ws, subdir="../outside")

    # Line-range read + secret redaction + path/env protection
    sliced = workspace_service.read_file_range(ws, "backend/app/api/students.py", start_line=1, end_line=3)
    assert sliced["start_line"] == 1
    assert sliced["end_line"] == 3
    assert sliced["truncated"] is True
    assert "    1: " in sliced["content"]

    secret_read = workspace_service.read_file_range(ws, "backend/app/config_notes.py", start_line=1, end_line=5)
    assert "AIzaSyFakeSecretValue12345678901234" not in secret_read["content"]
    assert "[REDACTED_SECRET]" in secret_read["content"]
    assert secret_read["secrets_redacted"] >= 1

    with pytest.raises(ValidationError):
        workspace_service.read_file_range(ws, "backend/.env")
    with pytest.raises(ValidationError):
        workspace_service.read_file_range(ws, "../../etc/passwd")

    # Literal search redacts secrets
    srch = workspace_service.search_code(ws, "API_KEY")
    assert srch["count"] == 1
    assert "AIzaSyFakeSecretValue12345678901234" not in srch["matches"][0]["snippet"]

    # Related files (import graph + reverse importers + cycles)
    rel_svc = workspace_service.get_related_files(ws, "backend/app/services/student_service.py")
    assert "backend/app/models.py" in rel_svc["imports"]
    assert "backend/app/api/students.py" in rel_svc["imported_by"]

    rel_cyc = workspace_service.get_related_files(ws, "backend/app/cycle_a.py")
    assert len(rel_cyc["circular_imports"]) >= 1

    # 1-hop import expansion during retrieval
    retrieved_paths = [p for p, _ in workspace_service.retrieve_relevant_files(ws, "students", active_file="backend/app/api/students.py", max_files=6)]
    assert "backend/app/api/students.py" in retrieved_paths
    assert "backend/app/services/student_service.py" in retrieved_paths

    # Cache invalidation on manual write (_reindex refreshes API map & import graph)
    workspace_service.write_manual_file(
        db_session,
        ws,
        "backend/app/api/teachers.py",
        "from fastapi import APIRouter\nrouter = APIRouter(prefix='/api/teachers')\n@router.get('')\ndef list_teachers():\n    return []\n",
    )
    updated_amap = workspace_service.get_project_api_map(ws)
    assert any(ep["path"] == "/api/teachers" for ep in updated_amap["endpoints"])

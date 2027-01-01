"""Generator Phase 7 tests: Architecture detection, mandatory manifests & local import verification."""

import pytest

from app.agent.autonomous import _build_targeted_repair_prompt, evaluate_completion_gate
from app.sandbox.universal_verifier import (
    STATUS_FAILED,
    STATUS_PASSED,
    UniversalVerificationEngine,
    detect_project_profile,
)
from tests.test_universal_verifier import MockDockerRunner


def test_localstorage_and_common_words_do_not_trigger_ai_ml():
    files = {
        "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        "frontend/src/services/api.js": (
            "const token = localStorage.getItem('access_token');\n"
            "const label = 'storage average fragment drag';\n"
            "export const getItems = () => fetch('/api/products', { headers: { token, label } });\n"
        ),
        "frontend/src/App.jsx": "import { getItems } from './services/api.js'; export default () => { getItems(); return null; };\n",
    }
    prof = detect_project_profile(files, "commerce-web")
    assert prof.is_ai_ml is False
    assert "react" in prof.frontend_frameworks
    assert "fastapi" in prof.backend_frameworks
    assert prof.architecture == "fullstack"


def test_real_ai_ml_and_rag_projects_still_detected():
    ml_prof = detect_project_profile({"train.py": "import sklearn\nimport pandas as pd\n"}, "ml-demo")
    assert ml_prof.is_ai_ml is True
    assert ml_prof.architecture == "ai_ml"

    rag_prof = detect_project_profile(
        {"pipeline.py": "from langchain import OpenAI\n# RAG pipeline with embeddings\n"},
        "rag-demo",
    )
    assert rag_prof.is_ai_ml is True
    assert rag_prof.architecture == "ai_ml"

    nb_prof = detect_project_profile({"analysis.ipynb": '{"cells": []}'}, "nb-demo")
    assert nb_prof.is_ai_ml is True


def test_react_detection_without_package_json():
    jsx_prof = detect_project_profile(
        {"frontend/src/App.jsx": "export default function App() { return <div />; }\n"},
        "fe-only",
    )
    assert "react" in jsx_prof.frontend_frameworks
    assert jsx_prof.architecture == "frontend"

    js_imp_prof = detect_project_profile(
        {"src/entry.js": "import React from 'react';\nconsole.log(React);\n"},
        "fe-js",
    )
    assert "react" in js_imp_prof.frontend_frameworks
    assert "node" in js_imp_prof.runtimes_required


@pytest.mark.asyncio
async def test_pure_stdlib_python_script_stays_valid_without_manifest():
    files = {
        "script.py": "import json\nimport os\nfrom pathlib import Path\nprint(json.dumps({'cwd': str(Path(os.getcwd()))}))\n",
    }
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=False))
    rep = await eng.verify(user_id="u1", files=files, project_name="stdlib-tool")
    assert rep["passed"] is True
    assert rep["stages"]["static"] == STATUS_PASSED
    assert rep["completeness_summary"]["missing_dependencies"] == []
    assert rep["completeness_summary"]["unresolved_local_imports"] == []
    assert evaluate_completion_gate(rep) == []


@pytest.mark.asyncio
async def test_missing_manifests_and_deps_block_completion():
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=False))

    # FastAPI without requirements.txt
    py_rep = await eng.verify(
        user_id="u1",
        files={"backend/app/main.py": "from fastapi import FastAPI\nimport sqlalchemy\napp = FastAPI()\n"},
        project_name="fa-no-req",
    )
    assert py_rep["stages"]["static"] == STATUS_FAILED
    assert py_rep["overall_status"] == "FAILED"
    assert "python_dependencies" in py_rep["completeness_summary"]["missing_dependencies"]
    assert "python_declared_dependencies" in py_rep["completeness_summary"]["missing_dependencies"]
    blockers = evaluate_completion_gate(py_rep)
    assert any("python_dependencies" in b for b in blockers)

    # React without package.json
    js_rep = await eng.verify(
        user_id="u1",
        files={
            "frontend/src/App.jsx": "import axios from 'axios';\nexport default function App() { return axios ? <div /> : null; }\n"
        },
        project_name="react-no-pkg",
    )
    assert js_rep["stages"]["static"] == STATUS_FAILED
    assert js_rep["overall_status"] == "FAILED"
    assert "package_json_present" in js_rep["completeness_summary"]["missing_dependencies"]
    assert "js_declared_dependencies" in js_rep["completeness_summary"]["missing_dependencies"]
    js_blockers = evaluate_completion_gate(js_rep)
    assert any("package_json_present" in b for b in js_blockers)


@pytest.mark.asyncio
async def test_unresolved_python_and_js_local_imports_detected_and_fed_to_repair():
    # Reproduces the exact 4-file defective e-commerce output from the isolated UI test
    defective_files = {
        "backend/.env.example": "DATABASE_URL=sqlite:///./commerce.db\n",
        "backend/app/main.py": (
            "from fastapi import FastAPI\n"
            "from app.routers import auth, products\n"
            "from app.models.product import Product\n"
            "from app.schemas.user import UserSchema\n"
            "from .missing_helper import helper\n"
            "app = FastAPI()\n"
            "app.include_router(auth.router)\n"
        ),
        "frontend/src/App.jsx": (
            "import Home from './pages/Home';\n"
            "import { AuthProvider } from './contexts/AuthContext';\n"
            "import api from './services/api';\n"
            "export default function App() { return <AuthProvider><Home /></AuthProvider>; }\n"
        ),
        "frontend/src/services/api.js": (
            "import axios from 'axios';\n"
            "const t = localStorage.getItem('token');\n"
            "export default axios.create({ headers: { Authorization: t } });\n"
        ),
    }
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=False))
    rep = await eng.verify(user_id="u1", files=defective_files, project_name="commerce-web-include-product")

    assert rep["profile"]["is_ai_ml"] is False
    assert rep["profile"]["architecture"] == "fullstack"
    assert set(rep["adapters_used"]) >= {"python", "javascript", "fullstack"}
    assert rep["overall_status"] == "FAILED"
    assert rep["passed"] is False

    by_name = {c["name"]: c for c in rep["checks"]}
    assert by_name["python_dependencies"]["passed"] is False
    assert by_name["python_dependencies"]["required"] is True
    assert by_name["package_json_present"]["passed"] is False
    assert by_name["package_json_present"]["required"] is True
    assert by_name["python_local_imports_resolve"]["passed"] is False
    assert "app.routers" in by_name["python_local_imports_resolve"]["detail"]
    assert "app.models.product" in by_name["python_local_imports_resolve"]["detail"]
    assert "app.schemas.user" in by_name["python_local_imports_resolve"]["detail"]
    assert "missing_helper" in by_name["python_local_imports_resolve"]["detail"]
    assert by_name["js_imports_resolve"]["passed"] is False
    assert "./pages/Home" in by_name["js_imports_resolve"]["detail"]
    assert "./contexts/AuthContext" in by_name["js_imports_resolve"]["detail"]

    unresolved = rep["completeness_summary"]["unresolved_local_imports"]
    assert len(unresolved) == 2

    blockers = evaluate_completion_gate(rep)
    assert any("Unresolved local imports" in b for b in blockers)

    repair_prompt = _build_targeted_repair_prompt(
        "Create e-commerce app",
        rep,
        defective_files,
        attempt=1,
        max_attempts=2,
    )
    assert "Unresolved local imports" in repair_prompt
    assert "./pages/Home" in repair_prompt
    assert "app.models.product" in repair_prompt


@pytest.mark.asyncio
async def test_valid_relative_and_package_python_imports_pass_without_false_positives():
    files = {
        "backend/requirements.txt": "fastapi\nuvicorn\nsqlalchemy\n",
        "backend/app/__init__.py": "",
        "backend/app/database.py": "from sqlalchemy import create_engine\nBase = object\n",
        "backend/app/models/__init__.py": "from .product import Product\n",
        "backend/app/models/product.py": "class Product: pass\n",
        "backend/app/routers/products.py": "from fastapi import APIRouter\nfrom ..models import Product\nrouter = APIRouter()\n",
        "backend/app/main.py": (
            "from fastapi import FastAPI\n"
            "from app.database import Base\n"
            "from app.models.product import Product\n"
            "from app.routers import products\n"
            "app = FastAPI()\n"
            "app.include_router(products.router)\n"
        ),
    }
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=False))
    rep = await eng.verify(user_id="u1", files=files, project_name="valid-py")
    by_name = {c["name"]: c for c in rep["checks"]}
    assert by_name["python_local_imports_resolve"]["passed"] is True
    assert by_name["python_declared_dependencies"]["passed"] is True
    assert rep["stages"]["static"] == STATUS_PASSED
    assert rep["completeness_summary"]["unresolved_local_imports"] == []

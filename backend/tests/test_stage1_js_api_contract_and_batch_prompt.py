"""Stage 1 regression tests: Exact Cross-File JS/API Contract & build_batch_prompt Visibility."""

from __future__ import annotations

from app.agent.project_builder import (
    _summarize_existing_interfaces,
    build_batch_prompt,
    detect_project_stack,
)
from app.sandbox.universal_verifier import (
    JavaScriptNodeAdapter,
    _find_js_service_contract_issues,
    detect_project_profile,
)


def test_interface_summary_emits_exact_default_export_and_service_methods():
    summary = _summarize_existing_interfaces(
        {
            "frontend/src/services/api.js": (
                "import axios from 'axios';\n"
                "const api = axios.create({ baseURL: 'http://localhost:8080/api' });\n"
                "export const studentService = {\n"
                "  getAll: () => api.get('/students'),\n"
                "  getById: (id) => api.get(`/students/${id}`),\n"
                "  create: (s) => api.post('/students', s),\n"
                "  update: (id, s) => api.put(`/students/${id}`, s),\n"
                "  delete: (id) => api.delete(`/students/${id}`),\n"
                "  search: (q) => api.get(`/students?query=${q}`),\n"
                "};\n"
                "export default api;\n"
            )
        }
    )
    assert "default=api" in summary
    assert "named=[studentService]" in summary
    assert "studentService.{getAll, getById, create, update, delete, search}" in summary
    assert "axiosBaseURL='http://localhost:8080/api'" in summary


def test_interface_summary_preserves_express_router_mount_prefixes():
    summary = _summarize_existing_interfaces(
        {
            "backend/src/server.js": (
                "import express from 'express';\n"
                "import studentRouter from './routes/students.js';\n"
                "const app = express();\n"
                "app.use('/api/students', studentRouter);\n"
                "app.use('/api/courses', require('./routes/courses.js'));\n"
            ),
            "backend/src/routes/students.js": (
                "import { Router } from 'express';\n"
                "const router = Router();\n"
                "router.get('/', (req, res) => res.json([]));\n"
                "router.get('/:id', (req, res) => res.json({}));\n"
                "router.post('/', (req, res) => res.status(201).json({}));\n"
                "export default router;\n"
            ),
            "backend/src/routes/courses.js": (
                "const router = require('express').Router();\n"
                "router.get('/', (req, res) => res.json([]));\n"
                "module.exports = router;\n"
            ),
        }
    )
    assert "GET /api/students" in summary
    assert "GET /api/students/:id" in summary
    assert "POST /api/students" in summary
    assert "GET /api/courses" in summary


def test_build_batch_prompt_uses_budgeted_priority_list_instead_of_first_40():
    # Create 50 alphabetically early files so z-prefixed critical files would be dropped by [:40]
    early = [f"docs/aaa_{i:02d}.md" for i in range(50)]
    critical = [
        "backend/src/controllers/StudentController.java",
        "frontend/src/services/api.js",
        "frontend/src/contexts/AuthContext.jsx",
    ]
    existing = early + critical
    stack = detect_project_stack("Create a React and Spring Boot student management system")
    prompt = build_batch_prompt(
        "Create a React and Spring Boot student management system",
        stack,
        {"required_files": [{"path": "frontend/src/pages/Dashboard.jsx", "layer": "frontend_ui"}]},
        {"key": "frontend_ui", "label": "Frontend UI", "target_files": ["frontend/src/pages/Dashboard.jsx"]},
        existing_files=existing,
    )
    for p in critical:
        assert p in prompt
    assert "omitted for budget" not in prompt or "frontend/src/services/api.js" in prompt
    # Layer rules enforce exact default vs named imports and service method existence
    assert "Match default vs named imports EXACTLY" in prompt
    assert "service.method()" in prompt


def test_build_batch_prompt_spring_boot_layer_rules_enforce_validation_null_safety_and_404():
    stack = detect_project_stack("Create a React and Spring Boot student management system with SQLite")
    svc_prompt = build_batch_prompt(
        "Create a student management system",
        stack,
        {"required_files": []},
        {"key": "backend_services", "label": "Services", "target_files": ["backend/src/main/java/com/app/service/StudentService.java"]},
        existing_files=[],
    )
    assert "Guard nullable string fields" in svc_prompt
    entry_prompt = build_batch_prompt(
        "Create a student management system",
        stack,
        {"required_files": []},
        {"key": "backend_entry", "label": "Entry", "target_files": ["backend/src/main/java/com/app/controller/StudentController.java"]},
        existing_files=[],
    )
    assert "@Valid" in entry_prompt
    assert "HTTP 404" in entry_prompt


def test_js_service_contract_catches_cacd4e9b_dashboard_defect():
    files = {
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"^18.2.0","react-dom":"^18.2.0","axios":"^1.6.0"}}',
        "frontend/src/services/api.js": (
            "import axios from 'axios';\n"
            "const api = axios.create({ baseURL: 'http://localhost:8080/api' });\n"
            "export const studentService = {\n"
            "  getAll: () => api.get('/students'),\n"
            "  getById: (id) => api.get(`/students/${id}`),\n"
            "  create: (s) => api.post('/students', s),\n"
            "  update: (id, s) => api.put(`/students/${id}`, s),\n"
            "  delete: (id) => api.delete(`/students/${id}`),\n"
            "  search: (q) => api.get(`/students?query=${q}`),\n"
            "};\n"
            "export default api;\n"
        ),
        "frontend/src/pages/Dashboard.jsx": (
            "import React, { useEffect, useState } from 'react';\n"
            "import studentService from '../services/api';\n"
            "export default function Dashboard() {\n"
            "  const [count, setCount] = useState(0);\n"
            "  useEffect(() => { studentService.getCount().then(r => setCount(r.data)); }, []);\n"
            "  return <div>{count}</div>;\n"
            "}\n"
        ),
    }
    issues = _find_js_service_contract_issues(files)
    assert any("default import 'studentService' gets 'api'" in i for i in issues)
    assert any("'studentService.getCount()' is not defined" in i for i in issues)

    profile = detect_project_profile(files, "student-demo")
    checks = JavaScriptNodeAdapter().static_checks(files, profile)
    svc_chk = next((c for c in checks if c["name"] == "js_service_contracts"), None)
    assert svc_chk is not None
    assert svc_chk["passed"] is False
    assert svc_chk["required"] is True


def test_js_service_contract_passes_valid_imports_aliases_and_spreads():
    files = {
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"^18.2.0","react-dom":"^18.2.0","axios":"^1.6.0"}}',
        "frontend/src/services/api.js": (
            "import axios from 'axios';\n"
            "const api = axios.create({ baseURL: 'http://localhost:8080/api' });\n"
            "export const studentService = {\n"
            "  getAll: () => api.get('/students'),\n"
            "  getCount: () => api.get('/students/count'),\n"
            "};\n"
            "export const extendedService = { ...studentService, ping: () => api.get('/ping') };\n"
            "export default api;\n"
        ),
        "frontend/src/pages/Dashboard.jsx": (
            "import React, { useEffect, useState } from 'react';\n"
            "import api, { studentService as svc, extendedService } from '../services/api';\n"
            "export default function Dashboard() {\n"
            "  const [count, setCount] = useState(0);\n"
            "  useEffect(() => {\n"
            "    svc.getCount().then(r => setCount(r.data));\n"
            "    api.get('/health');\n"
            "    extendedService.getAll();\n"
            "  }, []);\n"
            "  return <div>{count}</div>;\n"
            "}\n"
        ),
    }
    assert _find_js_service_contract_issues(files) == []


def test_js_service_contract_checks_default_object_export_and_alias_missing_method():
    files = {
        "frontend/src/services/api.js": (
            "export default {\n"
            "  getAll: () => fetch('/api/items'),\n"
            "  create: (x) => fetch('/api/items', { method: 'POST', body: JSON.stringify(x) }),\n"
            "};\n"
            "export const itemService = { list: () => fetch('/api/items') };\n"
        ),
        "frontend/src/pages/Items.jsx": (
            "import api, { itemService as svc } from '../services/api';\n"
            "export function run() { api.getAll(); api.removeAll(); svc.list(); svc.missingOp(); }\n"
        ),
    }
    issues = _find_js_service_contract_issues(files)
    assert any("'api.removeAll()' is not defined" in i for i in issues)
    assert any("'svc.missingOp()' is not defined" in i for i in issues)
    assert not any("api.getAll" in i or "svc.list" in i for i in issues)

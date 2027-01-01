"""Stage 3: Stack and Cross-File Contract Integrity regression tests.

Covers:
1. JavaScript/React contracts:
   - Missing default exports on default imports (vs valid default / export * / module.exports / import type).
   - Missing named exports and default-vs-named export collisions.
   - Missing service methods called on exported service objects.
   - React component unknown prop detection (vs valid props, ...rest, {...spread}, data-*/aria-*).
2. Frontend-Backend API contracts:
   - Express mounted router prefixes (`app.use('/api/items', router)`).
   - Missing backend endpoints and unmatched frontend calls.
   - HTTP method mismatches (`DELETE` when only `GET`/`POST` exist) without false positives on verb-less frameworks.
   - Request/response field mismatches against Mongoose, Prisma, Pydantic, and Java entities.
3. Backend architecture & database contracts:
   - React + Node.js/Express: Mongoose query/update fields, strict:false & timestamps:true handling, advisory Express checks.
   - React + FastAPI: Python cross-file module/class calls, SQLAlchemy missing PK, bad ForeignKey, bad filter_by field.
   - React + Spring Boot: Java signature arity mismatch, missing @Id on @Entity, JPA derived query field mismatch, @Query & Lombok skipped.
4. Valid full-stack projects (React+Express, React+FastAPI, React+Spring Boot) producing zero false-positive required failures.
5. Stack isolation (Java checks never run on Python projects and vice versa).
6. Autonomous pipeline wiring (repair target check names + method_mismatches surfaced in API contract diagnostics).
"""

from __future__ import annotations

from app.agent import autonomous as auto
from app.agent.project_builder import (
    _extract_backend_entity_fields,
    check_frontend_backend_contract,
)
from app.sandbox.universal_verifier import (
    JavaScriptNodeAdapter,
    JavaSpringAdapter,
    PythonAdapter,
    detect_project_profile,
)


def _check_map(checks: list[dict]) -> dict[str, dict]:
    return {c["name"]: c for c in checks}


# ---------------------------------------------------------------------------
# 1. JavaScript and React contracts
# ---------------------------------------------------------------------------


def test_js_default_export_missing_detected() -> None:
    files = {
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0"}}',
        "frontend/src/utils/math.js": "export const add = (a, b) => a + b;\nexport const sub = (a, b) => a - b;\n",
        "frontend/src/App.jsx": (
            "import React from 'react';\n"
            "import add from './utils/math';\n"
            "export default function App() { return <div>{add(1, 2)}</div>; }\n"
        ),
    }
    profile = detect_project_profile(files)
    checks = _check_map(JavaScriptNodeAdapter().static_checks(files, profile))
    assert "js_default_export_present" in checks
    assert checks["js_default_export_present"]["passed"] is False
    assert checks["js_default_export_present"]["required"] is True
    assert "math.js" in checks["js_default_export_present"]["detail"]


def test_js_default_export_valid_patterns_no_false_positive() -> None:
    files = {
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0"}}',
        "frontend/src/a.js": "export default function A() { return 1; }\nexport const extra = 2;\n",
        "frontend/src/b.js": "export * from './a';\nexport const b = 3;\n",
        "frontend/src/c.js": "const C = () => 4;\nexport { C as default };\nexport const helper = 5;\n",
        "frontend/src/d.js": "module.exports = { run: () => 6 };\n",
        "frontend/src/e.ts": "export interface MyType { id: number; }\n",
        "frontend/src/App.tsx": (
            "import React from 'react';\n"
            "import A from './a';\n"
            "import B from './b';\n"
            "import C from './c';\n"
            "import D from './d';\n"
            "import type MyType from './e';\n"
            "export default function App() { return <div>{A()}{B()}{C()}{D.run()}</div>; }\n"
        ),
    }
    profile = detect_project_profile(files)
    checks = _check_map(JavaScriptNodeAdapter().static_checks(files, profile))
    assert "js_default_export_present" not in checks


def test_js_named_export_and_service_method_mismatch_detected() -> None:
    files = {
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0"}}',
        "frontend/src/services/itemService.js": (
            "export const itemService = {\n"
            "  list: async () => [],\n"
            "  create: async (payload) => payload,\n"
            "};\n"
            "export const helperFn = () => true;\n"
        ),
        "frontend/src/App.jsx": (
            "import React from 'react';\n"
            "import { itemService, missingExport } from './services/itemService';\n"
            "export default function App() {\n"
            "  itemService.deleteById(1);\n"
            "  return <div>{String(missingExport)}</div>;\n"
            "}\n"
        ),
    }
    profile = detect_project_profile(files)
    checks = _check_map(JavaScriptNodeAdapter().static_checks(files, profile))
    assert checks["js_named_exports_match"]["passed"] is False
    assert "missingExport" in checks["js_named_exports_match"]["detail"]
    assert checks["js_service_contracts"]["passed"] is False
    assert "deleteById" in checks["js_service_contracts"]["detail"]


def test_react_component_props_mismatch_and_safe_skips() -> None:
    files = {
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0"}}',
        "frontend/src/components/Badge.jsx": (
            "import React from 'react';\n"
            "export default function Badge({ label, tone = 'info' }) {\n"
            "  return <span data-tone={tone}>{label}</span>;\n"
            "}\n"
        ),
        "frontend/src/components/FlexibleCard.jsx": (
            "import React from 'react';\n"
            "export function FlexibleCard({ title, ...rest }) {\n"
            "  return <div {...rest}>{title}</div>;\n"
            "}\n"
        ),
        "frontend/src/App.jsx": (
            "import React from 'react';\n"
            "import Badge from './components/Badge';\n"
            "import { FlexibleCard } from './components/FlexibleCard';\n"
            "export default function App() {\n"
            "  const dynamicProps = { label: 'ok' };\n"
            "  return (\n"
            "    <div>\n"
            "      <Badge label='hi' colr='red' />\n"
            "      <Badge label='ok' tone='warn' data-testid='b' aria-label='badge' className='x' />\n"
            "      <Badge {...dynamicProps} extraAllowed='yes' />\n"
            "      <FlexibleCard title='t' customProp={123} />\n"
            "    </div>\n"
            "  );\n"
            "}\n"
        ),
    }
    profile = detect_project_profile(files)
    checks = _check_map(JavaScriptNodeAdapter().static_checks(files, profile))
    assert "react_component_props" in checks
    assert checks["react_component_props"]["passed"] is False
    detail = checks["react_component_props"]["detail"]
    assert "colr" in detail
    assert "extraAllowed" not in detail
    assert "customProp" not in detail
    assert "data-testid" not in detail
    assert "aria-label" not in detail


# ---------------------------------------------------------------------------
# 2. Frontend-Backend API contracts & entity extraction
# ---------------------------------------------------------------------------


def test_express_mounted_router_and_http_method_mismatch() -> None:
    files = {
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0", "axios": "^1.6.0"}}',
        "frontend/src/services/api.js": (
            "import axios from 'axios';\n"
            "const api = axios.create({ baseURL: '/api' });\n"
            "export const listTasks = () => api.get('/tasks');\n"
            "export const removeTasks = () => api.delete('/tasks');\n"
            "export const loadGhost = () => api.get('/ghost-route');\n"
        ),
        "backend/package.json": '{"dependencies": {"express": "^4.18.0"}}',
        "backend/server.js": (
            "const express = require('express');\n"
            "const taskRoutes = require('./routes/tasks');\n"
            "const app = express();\n"
            "app.use('/api/tasks', taskRoutes);\n"
            "app.listen(5000);\n"
        ),
        "backend/routes/tasks.js": (
            "const express = require('express');\n"
            "const router = express.Router();\n"
            "router.get('/', (req, res) => res.json([]));\n"
            "router.post('/', (req, res) => res.json(req.body));\n"
            "module.exports = router;\n"
        ),
    }
    report = check_frontend_backend_contract(
        files, {"is_fullstack": True, "frontend": "react", "backend": "express"}
    )
    assert report["applicable"] is True
    assert report["passed"] is False
    assert "/api/tasks" in report["backend_routes"]
    assert "GET" in report["backend_route_methods"]["/api/tasks"]
    assert "POST" in report["backend_route_methods"]["/api/tasks"]
    assert any(m["path"] == "/api/tasks" and m["method"] == "DELETE" for m in report["method_mismatches"])
    assert "/api/ghost-route" in report["unmatched_frontend_calls"]


def test_mongoose_and_prisma_entity_field_extraction() -> None:
    files = {
        "backend/models/Task.js": (
            "const mongoose = require('mongoose');\n"
            "const taskSchema = new mongoose.Schema({\n"
            "  title: { type: String, required: true },\n"
            "  done: { type: Boolean, default: false },\n"
            "}, { timestamps: true });\n"
            "module.exports = mongoose.model('Task', taskSchema);\n"
        ),
        "backend/models/Flex.js": (
            "const mongoose = require('mongoose');\n"
            "const flexSchema = new mongoose.Schema({ known: String }, { strict: false });\n"
            "module.exports = mongoose.model('Flex', flexSchema);\n"
        ),
        "backend/prisma/schema.prisma": (
            "model Project {\n"
            "  id    Int    @id @default(autoincrement())\n"
            "  name  String\n"
            "  @@map(\"projects\")\n"
            "}\n"
        ),
    }
    entities = _extract_backend_entity_fields(files)
    assert "task" in entities
    assert {"title", "done", "_id", "id", "createdAt", "updatedAt"}.issubset(entities["task"]["fields"])
    assert "flex" not in entities  # strict: false skipped
    assert "project" in entities
    assert {"id", "name"}.issubset(entities["project"]["fields"])
    assert "@@map" not in entities["project"]["fields"]


def test_mongoose_query_fields_and_express_contract_checks() -> None:
    files = {
        "backend/package.json": '{"dependencies": {"express": "^4.18.0", "mongoose": "^8.0.0"}}',
        "backend/models/Task.js": (
            "const mongoose = require('mongoose');\n"
            "const taskSchema = new mongoose.Schema({\n"
            "  title: String,\n"
            "  completed: Boolean,\n"
            "}, { timestamps: true });\n"
            "module.exports = mongoose.model('Task', taskSchema);\n"
        ),
        "backend/routes/tasks.js": (
            "const express = require('express');\n"
            "const Task = require('../models/Task');\n"
            "const router = express.Router();\n"
            "router.get('/', async (req, res) => {\n"
            "  const items = await Task.find({ isDone: true, createdAt: { $ne: null } });\n"
            "  res.json(items);\n"
            "});\n"
            "module.exports = router;\n"
        ),
        "backend/server.js": (
            "const express = require('express');\n"
            "const mongoose = require('mongoose');\n"
            "mongoose.connect(process.env.MONGO_URI);\n"
            "const app = express();\n"
            "app.use('/api/tasks', require('./routes/tasks'));\n"
            "app.use((err, req, res, next) => res.status(500).json({ error: err.message }));\n"
        ),
    }
    profile = detect_project_profile(files)
    checks = _check_map(JavaScriptNodeAdapter().static_checks(files, profile))
    assert checks["js_mongoose_query_fields"]["passed"] is False
    assert "isDone" in checks["js_mongoose_query_fields"]["detail"]
    assert "createdAt" not in checks["js_mongoose_query_fields"]["detail"]
    assert checks["express_error_handling"]["passed"] is True
    assert checks["express_database_config"]["passed"] is True
    assert checks["express_validation"]["required"] is False


def test_frontend_backend_field_mismatch_and_verbless_route_no_false_positive() -> None:
    files = {
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0", "axios": "^1.6.0"}}',
        "frontend/src/App.jsx": (
            "import axios from 'axios';\n"
            "export const createTask = (data) => axios.post('/api/tasks', { taskTitle: data });\n"
            "export const deleteTask = (id) => axios.delete(`/api/tasks/${id}`);\n"
        ),
        "backend/requirements.txt": "django\n",
        "backend/models.py": (
            "from django.db import models\n"
            "class Task(models.Model):\n"
            "    title = models.CharField(max_length=100)\n"
        ),
        "backend/urls.py": (
            "from django.urls import path\n"
            "urlpatterns = [\n"
            "    path('api/tasks', lambda r: None),\n"
            "    path('api/tasks/<int:id>', lambda r, id: None),\n"
            "]\n"
        ),
    }
    report = check_frontend_backend_contract(
        files, {"is_fullstack": True, "frontend": "react", "backend": "django"}
    )
    # Django path() does not declare HTTP methods statically -> must NOT false-positive
    assert report["applicable"] is True
    assert report["method_mismatches"] == []


def test_fastapi_request_response_field_mismatch() -> None:
    files = {
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0", "axios": "^1.6.0"}}',
        "frontend/src/App.jsx": (
            "import React, { useState } from 'react';\n"
            "import axios from 'axios';\n"
            "export default function App() {\n"
            "  const [task, setTask] = useState({ titel: 'Buy milk' });\n"
            "  const create = () => axios.post('/api/tasks', task);\n"
            "  return <button onClick={create}>{task.titel}</button>;\n"
            "}\n"
        ),
        "backend/requirements.txt": "fastapi\npydantic\n",
        "backend/schemas.py": (
            "from pydantic import BaseModel\n"
            "class Task(BaseModel):\n"
            "    title: str\n"
            "    done: bool = False\n"
        ),
        "backend/main.py": (
            "from fastapi import FastAPI\n"
            "from schemas import Task\n"
            "app = FastAPI()\n"
            "@app.post('/api/tasks')\n"
            "def create_task(payload: Task):\n"
            "    return payload\n"
        ),
    }
    report = check_frontend_backend_contract(
        files, {"is_fullstack": True, "frontend": "react", "backend": "fastapi"}
    )
    assert report["applicable"] is True
    assert report["passed"] is False
    assert any("titel" in str(m) for m in report["field_mismatches"])


# ---------------------------------------------------------------------------
# 3. Python / FastAPI backend architecture & SQLAlchemy DB contracts
# ---------------------------------------------------------------------------


def test_python_cross_file_references_and_sqlalchemy_contracts() -> None:
    files = {
        "backend/requirements.txt": "fastapi\nsqlalchemy\npydantic\n",
        "backend/services/user_service.py": (
            "class UserService:\n"
            "    def get_user(self, user_id: int):\n"
            "        return user_id\n"
            "def helper_ok():\n"
            "    return True\n"
        ),
        "backend/models.py": (
            "from sqlalchemy import Column, Integer, String, ForeignKey\n"
            "from sqlalchemy.orm import declarative_base\n"
            "Base = declarative_base()\n"
            "class User(Base):\n"
            "    __tablename__ = 'users'\n"
            "    id = Column(Integer, primary_key=True)\n"
            "    email = Column(String)\n"
            "class BrokenLog(Base):\n"
            "    __tablename__ = 'broken_logs'\n"
            "    user_id = Column(Integer, ForeignKey('users.missing_col'))\n"
        ),
        "backend/main.py": (
            "from fastapi import FastAPI\n"
            "from services import user_service\n"
            "from services.user_service import UserService\n"
            "from models import User\n"
            "app = FastAPI()\n"
            "@app.get('/api/users/{uid}')\n"
            "def read_user(uid: int, db):\n"
            "    svc = UserService()\n"
            "    svc.fetch_missing(uid)\n"
            "    user_service.unknown_fn()\n"
            "    return db.query(User).filter_by(username='alice').first()\n"
        ),
    }
    profile = detect_project_profile(files)
    checks = _check_map(PythonAdapter().static_checks(files, profile))
    assert checks["python_cross_file_references"]["passed"] is False
    ref_detail = checks["python_cross_file_references"]["detail"]
    assert "fetch_missing" in ref_detail
    assert "unknown_fn" in ref_detail

    assert checks["python_sqlalchemy_model_fields"]["passed"] is False
    sa_detail = checks["python_sqlalchemy_model_fields"]["detail"]
    assert "BrokenLog" in sa_detail
    assert "missing_col" in sa_detail
    assert "username" in sa_detail


# ---------------------------------------------------------------------------
# 4. Java / Spring Boot architecture & JPA DB contracts
# ---------------------------------------------------------------------------


def test_spring_boot_arity_entity_keys_and_jpa_repository_fields() -> None:
    files = {
        "backend/pom.xml": "<project><dependencies><dependency><artifactId>spring-boot-starter-data-jpa</artifactId></dependency></dependencies></project>",
        "backend/src/main/resources/application.properties": "spring.datasource.url=jdbc:h2:mem:testdb\n",
        "backend/src/main/java/com/acme/model/User.java": (
            "package com.acme.model;\n"
            "import jakarta.persistence.Entity;\n"
            "import jakarta.persistence.Id;\n"
            "@Entity\n"
            "public class User {\n"
            "    @Id\n"
            "    private Long id;\n"
            "    private String email;\n"
            "    private String fullName;\n"
            "}\n"
        ),
        "backend/src/main/java/com/acme/model/AuditLog.java": (
            "package com.acme.model;\n"
            "import jakarta.persistence.Entity;\n"
            "@Entity\n"
            "public class AuditLog {\n"
            "    private String message;\n"
            "}\n"
        ),
        "backend/src/main/java/com/acme/repo/UserRepository.java": (
            "package com.acme.repo;\n"
            "import com.acme.model.User;\n"
            "import org.springframework.data.jpa.repository.JpaRepository;\n"
            "import org.springframework.data.jpa.repository.Query;\n"
            "import java.util.List;\n"
            "public interface UserRepository extends JpaRepository<User, Long> {\n"
            "    List<User> findByFullNameContainingIgnoreCase(String name);\n"
            "    List<User> findByNonExistentField(String v);\n"
            "    @Query(\"select u from User u\")\n"
            "    List<User> findByCustomQueryIgnored(String v);\n"
            "}\n"
        ),
        "backend/src/main/java/com/acme/service/UserService.java": (
            "package com.acme.service;\n"
            "public class UserService {\n"
            "    public String greet(String name, int times) { return name; }\n"
            "}\n"
        ),
        "backend/src/main/java/com/acme/controller/UserController.java": (
            "package com.acme.controller;\n"
            "import com.acme.service.UserService;\n"
            "import org.springframework.web.bind.annotation.RestController;\n"
            "import org.springframework.web.bind.annotation.CrossOrigin;\n"
            "@RestController\n"
            "@CrossOrigin\n"
            "public class UserController {\n"
            "    private UserService userService;\n"
            "    public String hi() { return userService.greet(\"alice\"); }\n"
            "}\n"
        ),
    }
    profile = detect_project_profile(files)
    checks = _check_map(JavaSpringAdapter().static_checks(files, profile))

    assert checks["java_signature_arity"]["passed"] is False
    assert "expects 2 arg(s), got 1" in checks["java_signature_arity"]["detail"]

    assert checks["java_jpa_entity_keys"]["passed"] is False
    assert "AuditLog" in checks["java_jpa_entity_keys"]["detail"]
    assert "User.java" not in checks["java_jpa_entity_keys"]["detail"]

    assert checks["java_jpa_repository_fields"]["passed"] is False
    repo_detail = checks["java_jpa_repository_fields"]["detail"]
    assert "nonExistentField" in repo_detail
    assert "findByFullNameContainingIgnoreCase" not in repo_detail
    assert "findByCustomQueryIgnored" not in repo_detail


# ---------------------------------------------------------------------------
# 5. Valid full-stack projects must produce ZERO false-positive required failures
# ---------------------------------------------------------------------------


def test_valid_react_fastapi_project_has_zero_required_failures() -> None:
    files = {
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0", "react-dom": "^18.2.0", "axios": "^1.6.0"}}',
        "frontend/index.html": '<!doctype html><html><body><div id="root"></div></body></html>',
        "frontend/src/index.css": "body { margin: 0; font-family: sans-serif; }\n",
        "frontend/src/services/taskApi.js": (
            "import axios from 'axios';\n"
            "const api = axios.create({ baseURL: '/api' });\n"
            "export const taskApi = {\n"
            "  list: () => api.get('/tasks'),\n"
            "  create: (payload) => api.post('/tasks', payload),\n"
            "};\n"
        ),
        "frontend/src/components/TaskItem.jsx": (
            "import React from 'react';\n"
            "export default function TaskItem({ title }) { return <li>{title}</li>; }\n"
        ),
        "frontend/src/App.jsx": (
            "import React, { useEffect, useState } from 'react';\n"
            "import './index.css';\n"
            "import TaskItem from './components/TaskItem';\n"
            "import { taskApi } from './services/taskApi';\n"
            "export default function App() {\n"
            "  const [tasks, setTasks] = useState([]);\n"
            "  useEffect(() => { taskApi.list().then((r) => setTasks(r.data)); }, []);\n"
            "  return <ul>{tasks.map((t) => <TaskItem key={t.id} title={t.title} />)}</ul>;\n"
            "}\n"
        ),
        "backend/requirements.txt": "fastapi\nuvicorn\nsqlalchemy\npydantic\n",
        "backend/database.py": "from sqlalchemy import create_engine\nengine = create_engine('sqlite:///./app.db')\n",
        "backend/models.py": (
            "from sqlalchemy import Column, Integer, String\n"
            "from sqlalchemy.orm import declarative_base\n"
            "Base = declarative_base()\n"
            "class Task(Base):\n"
            "    __tablename__ = 'tasks'\n"
            "    id = Column(Integer, primary_key=True)\n"
            "    title = Column(String)\n"
        ),
        "backend/services/task_service.py": (
            "from models import Task\n"
            "def list_tasks(db):\n"
            "    return db.query(Task).filter_by(title='a').all()\n"
        ),
        "backend/main.py": (
            "from fastapi import FastAPI, HTTPException\n"
            "from pydantic import BaseModel\n"
            "from services import task_service\n"
            "app = FastAPI()\n"
            "class TaskIn(BaseModel):\n"
            "    title: str\n"
            "@app.get('/api/tasks')\n"
            "def get_tasks(db=None):\n"
            "    return task_service.list_tasks(db)\n"
            "@app.post('/api/tasks')\n"
            "def create_task(item: TaskIn):\n"
            "    if not item.title:\n"
            "        raise HTTPException(status_code=400, detail='empty')\n"
            "    return {'id': 1, 'title': item.title}\n"
        ),
    }
    profile = detect_project_profile(files)
    py_failed_req = [
        c for c in PythonAdapter().static_checks(files, profile)
        if c.get("required") and not c.get("passed")
    ]
    assert py_failed_req == []

    # Stack isolation: JavaSpringAdapter must not match Python+React project
    assert JavaSpringAdapter().matches(profile, files) is False

    report = check_frontend_backend_contract(
        files, {"is_fullstack": True, "frontend": "react", "backend": "fastapi"}
    )
    assert report["applicable"] is True
    assert report["method_mismatches"] == []
    assert report["unmatched_frontend_calls"] == []
    assert report["field_mismatches"] == []


def test_valid_react_express_project_has_zero_required_failures() -> None:
    files = {
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0", "react-dom": "^18.2.0", "axios": "^1.6.0"}}',
        "frontend/index.html": '<!doctype html><html><body><div id="root"></div></body></html>',
        "frontend/src/index.css": "body { margin: 0; font-family: sans-serif; }\n",
        "frontend/src/services/taskApi.js": (
            "import axios from 'axios';\n"
            "const api = axios.create({ baseURL: '/api' });\n"
            "export const taskApi = {\n"
            "  list: () => api.get('/tasks'),\n"
            "  create: (payload) => api.post('/tasks', payload),\n"
            "};\n"
        ),
        "frontend/src/components/TaskRow.jsx": (
            "import React from 'react';\n"
            "export default function TaskRow({ title }) { return <li>{title}</li>; }\n"
        ),
        "frontend/src/App.jsx": (
            "import React, { useEffect, useState } from 'react';\n"
            "import './index.css';\n"
            "import TaskRow from './components/TaskRow';\n"
            "import { taskApi } from './services/taskApi';\n"
            "export default function App() {\n"
            "  const [tasks, setTasks] = useState([]);\n"
            "  useEffect(() => { taskApi.list().then((r) => setTasks(r.data)); }, []);\n"
            "  return <ul>{tasks.map((t) => <TaskRow key={t._id} title={t.title} />)}</ul>;\n"
            "}\n"
        ),
        "backend/package.json": '{"dependencies": {"express": "^4.18.0", "mongoose": "^8.0.0", "zod": "^3.22.0"}}',
        "backend/models/Task.js": (
            "const mongoose = require('mongoose');\n"
            "const taskSchema = new mongoose.Schema({ title: String, done: Boolean }, { timestamps: true });\n"
            "module.exports = mongoose.model('Task', taskSchema);\n"
        ),
        "backend/routes/tasks.js": (
            "const express = require('express');\n"
            "const Task = require('../models/Task');\n"
            "const router = express.Router();\n"
            "router.get('/', async (req, res) => res.json(await Task.find({ done: false })));\n"
            "router.post('/', async (req, res) => res.status(201).json(await Task.create(req.body)));\n"
            "module.exports = router;\n"
        ),
        "backend/server.js": (
            "const express = require('express');\n"
            "const mongoose = require('mongoose');\n"
            "mongoose.connect(process.env.MONGO_URI);\n"
            "const app = express();\n"
            "app.use('/api/tasks', require('./routes/tasks'));\n"
            "app.use((err, req, res, next) => res.status(500).json({ error: err.message }));\n"
        ),
    }
    profile = detect_project_profile(files)
    js_checks = _check_map(JavaScriptNodeAdapter().static_checks(files, profile))
    for name in (
        "js_default_export_present",
        "js_named_exports_match",
        "js_service_contracts",
        "react_component_props",
        "js_mongoose_query_fields",
    ):
        if name in js_checks:
            assert js_checks[name]["passed"] is True, js_checks[name]

    assert js_checks["express_error_handling"]["passed"] is True
    assert js_checks["express_database_config"]["passed"] is True
    assert PythonAdapter().matches(profile, files) is False
    assert JavaSpringAdapter().matches(profile, files) is False

    report = check_frontend_backend_contract(
        files, {"is_fullstack": True, "frontend": "react", "backend": "express"}
    )
    assert report["applicable"] is True
    assert report["passed"] is True
    assert report["method_mismatches"] == []
    assert report["unmatched_frontend_calls"] == []
    assert report["field_mismatches"] == []


def test_valid_spring_boot_project_has_zero_stage3_required_failures() -> None:
    files = {
        "backend/pom.xml": "<project><dependencies><dependency><artifactId>spring-boot-starter-data-jpa</artifactId></dependency></dependencies></project>",
        "backend/src/main/resources/application.properties": "spring.datasource.url=jdbc:h2:mem:testdb\n",
        "backend/src/main/java/com/acme/model/Task.java": (
            "package com.acme.model;\n"
            "import jakarta.persistence.Entity;\n"
            "import jakarta.persistence.Id;\n"
            "@Entity\n"
            "public class Task {\n"
            "    @Id\n"
            "    private Long id;\n"
            "    private String title;\n"
            "    public String getTitle() { return title; }\n"
            "}\n"
        ),
        "backend/src/main/java/com/acme/repo/TaskRepository.java": (
            "package com.acme.repo;\n"
            "import com.acme.model.Task;\n"
            "import org.springframework.data.jpa.repository.JpaRepository;\n"
            "import java.util.List;\n"
            "public interface TaskRepository extends JpaRepository<Task, Long> {\n"
            "    List<Task> findByTitleContainingIgnoreCase(String title);\n"
            "}\n"
        ),
        "backend/src/main/java/com/acme/service/TaskService.java": (
            "package com.acme.service;\n"
            "import com.acme.model.Task;\n"
            "import com.acme.repo.TaskRepository;\n"
            "import java.util.List;\n"
            "public class TaskService {\n"
            "    private TaskRepository taskRepository;\n"
            "    public List<Task> search(String q) {\n"
            "        return taskRepository.findByTitleContainingIgnoreCase(q);\n"
            "    }\n"
            "}\n"
        ),
        "backend/src/main/java/com/acme/controller/TaskController.java": (
            "package com.acme.controller;\n"
            "import com.acme.model.Task;\n"
            "import com.acme.service.TaskService;\n"
            "import org.springframework.web.bind.annotation.RestController;\n"
            "import org.springframework.web.bind.annotation.CrossOrigin;\n"
            "import java.util.List;\n"
            "@RestController\n"
            "@CrossOrigin\n"
            "public class TaskController {\n"
            "    private TaskService taskService;\n"
            "    public List<Task> find(String q) { return taskService.search(q); }\n"
            "}\n"
        ),
    }
    profile = detect_project_profile(files)
    java_failed_req = [
        c for c in JavaSpringAdapter().static_checks(files, profile)
        if c.get("required") and not c.get("passed")
    ]
    assert java_failed_req == []
    # Stack isolation: PythonAdapter must not match Java project
    assert PythonAdapter().matches(profile, files) is False


# ---------------------------------------------------------------------------
# 6. Autonomous repair pipeline integration
# ---------------------------------------------------------------------------


def test_autonomous_repair_target_names_and_method_mismatch_context() -> None:
    expected = {
        "js_default_export_present",
        "js_service_contracts",
        "react_component_props",
        "js_mongoose_query_fields",
        "java_signature_arity",
        "java_jpa_repository_fields",
        "java_jpa_entity_keys",
        "python_cross_file_references",
        "python_sqlalchemy_model_fields",
    }
    assert expected.issubset(auto._REPAIR_TARGET_CHECK_NAMES)

    merged_files = {
        "frontend/package.json": '{"dependencies": {"react": "^18.2.0", "axios": "^1.6.0"}}',
        "frontend/src/api.js": (
            "import axios from 'axios';\n"
            "export const removeTasks = () => axios.delete('/api/tasks');\n"
        ),
        "backend/package.json": '{"dependencies": {"express": "^4.18.0"}}',
        "backend/server.js": (
            "const express = require('express');\n"
            "const app = express();\n"
            "app.get('/api/tasks', (req, res) => res.json([]));\n"
            "app.post('/api/tasks', (req, res) => res.json({}));\n"
            "app.listen(5000);\n"
        ),
    }
    report: dict = {"checks": [], "summary": {}}
    auto._apply_api_contract_check(
        report,
        merged_files,
        {"is_fullstack": True, "frontend": "react", "backend": "express"},
    )
    api_checks = [c for c in report["checks"] if c["name"] == "frontend_backend_api_contract"]
    assert len(api_checks) == 1
    assert api_checks[0]["passed"] is False
    assert "HTTP method mismatch" in api_checks[0]["detail"]
    collected = dict(auto._collect_repair_context_files(report, merged_files))
    assert "frontend/src/api.js" in collected

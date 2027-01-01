"""P0 Project Generator reliability regression tests.

Covers:
1. autonomous.py — repair context includes broken & imported file source within budget,
   relevant JS/Java errors, fingerprint stagnation stop, and working-file preservation.
2. universal_verifier.py — missing local Java imports, invalid Optional chaining,
   and per-controller / global Spring CORS checks.
3. project_builder.py — Axios baseURL double-/api/api/ prefix, entity field mismatches,
   raw AxiosResponse treated as array, and regression checks against both real HMS ZIPs.
"""

from pathlib import Path
import zipfile

import pytest

from app.agent.autonomous import (
    AutonomousAgentEngine,
    _apply_api_contract_check,
    _build_targeted_repair_prompt,
    _collect_repair_context_files,
)
from app.agent.project_builder import (
    check_frontend_backend_contract,
    detect_project_stack,
)
from app.agent.task_failover import SafeFileStaging
from app.database.models import Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.sandbox.universal_verifier import UniversalVerificationEngine, universal_verifier
from tests.conftest import MockAIProvider
from tests.test_universal_verifier import MockDockerRunner


def _load_zip_files(stored_filename: str) -> dict[str, str]:
    storage_root = Path(__file__).resolve().parent.parent / "data" / "storage"
    if not storage_root.exists():
        return {}
    matches = list(storage_root.rglob(stored_filename))
    if not matches:
        return {}
    out: dict[str, str] = {}
    with zipfile.ZipFile(matches[0], "r") as zf:
        for name in zf.namelist():
            if name.endswith("/"):
                continue
            parts = name.split("/", 1)
            rel = parts[1] if len(parts) == 2 else name
            out[rel] = zf.read(name).decode("utf-8", errors="replace")
    return out


# ---------------------------------------------------------------------------
# 1. autonomous.py — Targeted Repair Context, Budget & Stagnation Stop
# ---------------------------------------------------------------------------

def test_repair_prompt_includes_broken_and_imported_source_within_budget():
    files = {
        "frontend/src/pages/PatientForm.jsx": (
            "import React from 'react';\n"
            "import { createPatient, updatePatient } from '../services/api';\n"
            "export default function PatientForm() { return <form />; }\n"
        ),
        "frontend/src/services/api.js": (
            "import axios from 'axios';\n"
            "const api = axios.create({ baseURL: 'http://localhost:8080/api' });\n"
            "export const patientService = { create: (d) => api.post('/patients', d) };\n"
            "export default api;\n"
        ),
        "backend/src/main/java/com/app/controller/AuthController.java": (
            "package com.app.controller;\n"
            "import com.app.repository.UserRepository;\n"
            "@RestController public class AuthController {}\n"
        ),
        "frontend/src/pages/BigFile.jsx": "export const x = '" + ("A" * 8000) + "';\n",
    }
    report = {
        "failed_checks": [
            {
                "name": "js_named_exports_match",
                "required": True,
                "detail": "Mismatched named JS exports: frontend/src/pages/PatientForm.jsx: 'createPatient' is not exported by frontend/src/services/api.js",
            },
            {
                "name": "java_local_imports_resolve",
                "required": True,
                "detail": "Missing Java local import(s): backend/src/main/java/com/app/controller/AuthController.java: missing local import com.app.repository.UserRepository",
            },
        ],
        "diagnosis": {
            "findings": [
                {
                    "name": "js_named_exports_match",
                    "category": "dependency_error",
                    "message": "PatientForm.jsx imports missing createPatient",
                    "affected_files": [{"file": "frontend/src/pages/PatientForm.jsx", "line": 2}],
                    "suggested_fix": "Align imports with api.js",
                }
            ],
            "targeted_files": ["frontend/src/pages/PatientForm.jsx", "frontend/src/pages/BigFile.jsx"],
        },
        "completeness_summary": {},
        "integration_warnings": [],
        "execution_logs": [],
    }

    ctx = _collect_repair_context_files(report, files, max_total_chars=5000, max_file_chars=1500)
    ctx_map = dict(ctx)
    assert "frontend/src/pages/PatientForm.jsx" in ctx_map
    assert "frontend/src/services/api.js" in ctx_map  # imported dependency auto-included!
    assert "backend/src/main/java/com/app/controller/AuthController.java" in ctx_map
    assert sum(len(v) for _, v in ctx) <= 5200  # respects bounded budget

    prompt = _build_targeted_repair_prompt(
        "Build HMS", report, files, attempt=1, max_attempts=2, max_context_chars=5000
    )
    assert "JavaScript / Java / Contract verification errors:" in prompt
    assert "js_named_exports_match" in prompt
    assert "java_local_imports_resolve" in prompt
    assert "export const patientService" in prompt
    assert "import { createPatient, updatePatient }" in prompt
    assert "Keep previously working files untouched" in prompt


@pytest.mark.asyncio
async def test_repair_loop_stops_on_repeated_fingerprint_and_preserves_working_files(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))

    user = User(email="p0rep@example.com", full_name="P0Rep", password_hash="x")
    db_session.add(user)
    db_session.commit()

    parent = Task(user_id=user.id, title="Goal", description="Build app", task_type="autonomous_goal", status="running")
    db_session.add(parent)
    db_session.commit()
    sub = Task(user_id=user.id, parent_task_id=parent.id, title="Pack", description="Pack", task_type="tool", status="running")
    db_session.add(sub)
    db_session.commit()

    calls = {"n": 0}

    class StagnantRepairProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            calls["n"] += 1
            # Returns the exact same broken export mismatch + attempts empty overwrite of working file
            return ProviderChatResponse(
                content=(
                    "=== FILE: frontend/src/pages/PatientForm.jsx ===\n"
                    "```jsx\nimport { createPatient } from '../services/api';\n"
                    "export default function PatientForm() { return <div data-try='1' />; }\n```\n=== END FILE ===\n"
                    "=== FILE: frontend/src/utils/working.js ===\n"
                    "```js\n\n```\n=== END FILE ===\n"
                ),
                provider=self.name,
                model_id=model_id,
            )

    restore_providers.register(StagnantRepairProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    staging = SafeFileStaging()
    staging.stage_and_merge(
        task_id="build-1",
        candidate_files={
            "frontend/package.json": '{"name":"fe","dependencies":{"react":"18","react-dom":"18"},"scripts":{"build":"vite build"}}',
            "frontend/src/services/api.js": "export const patientService = { create: () => {} };\n",
            "frontend/src/pages/PatientForm.jsx": "import { createPatient } from '../services/api';\nexport default () => <form />;\n",
            "frontend/src/utils/working.js": "export const keepMe = () => 42;\n",
        },
    )

    import asyncio

    stack = detect_project_stack("Build a patient app with React")
    await engine._verify_repair_and_package(
        db_session,
        db_lock=asyncio.Lock(),
        user_id=user.id,
        task_obj=sub,
        parent_task=parent,
        cleaned_goal="Build a patient app with React",
        stack=stack,
        staging=staging,
        dep_context={},
        blueprint={},
        plan_snapshot=[],
        completed_keys=[],
        max_repair_attempts=3,
    )

    # Stopped immediately after attempt 1 returned the exact same diagnosis.fingerprint
    assert calls["n"] == 1
    assert sub.checkpoint_json["repair_stop_reason"] == "repeated_failure_fingerprint"
    # Working file was preserved untouched
    assert staging.files["frontend/src/utils/working.js"] == "export const keepMe = () => 42;\n"


# ---------------------------------------------------------------------------
# 2. universal_verifier.py — Missing Java imports, Optional misuse, CORS
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_java_verification_catches_missing_import_optional_misuse_and_cors():
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=False))
    files = {
        "backend/pom.xml": (
            "<project><parent><groupId>org.springframework.boot</groupId>"
            "<artifactId>spring-boot-starter-parent</artifactId><version>3.2.5</version></parent>"
            "<dependencies><dependency><artifactId>spring-boot-starter-web</artifactId></dependency></dependencies></project>"
        ),
        "backend/src/main/resources/application.properties": "server.port=8080\n",
        "backend/src/main/java/com/app/model/Appointment.java": (
            "package com.app.model;\n"
            "public class Appointment { private Long id; }\n"
        ),
        "backend/src/main/java/com/app/service/AppointmentService.java": (
            "package com.app.service;\n"
            "import com.app.model.Appointment;\n"
            "public class AppointmentService {\n"
            "    public Appointment updateAppointment(Long id, Appointment d) { return d; }\n"
            "}\n"
        ),
        "backend/src/main/java/com/app/controller/AppointmentController.java": (
            "package com.app.controller;\n"
            "import com.app.model.Appointment;\n"
            "import com.app.service.AppointmentService;\n"
            "import org.springframework.http.ResponseEntity;\n"
            "import org.springframework.web.bind.annotation.*;\n"
            "@RestController\n@RequestMapping(\"/api/appointments\")\n"
            "public class AppointmentController {\n"
            "    private AppointmentService appointmentService;\n"
            "    @PutMapping(\"/{id}\")\n"
            "    public ResponseEntity<Appointment> update(@PathVariable Long id, @RequestBody Appointment a) {\n"
            "        return appointmentService.updateAppointment(id, a).map(ResponseEntity::ok).orElse(ResponseEntity.notFound().build());\n"
            "    }\n"
            "}\n"
        ),
        "backend/src/main/java/com/app/controller/AuthController.java": (
            "package com.app.controller;\n"
            "import com.app.repository.UserRepository;\n"
            "import org.springframework.web.bind.annotation.*;\n"
            "@RestController\n@RequestMapping(\"/api/auth\")\n@CrossOrigin\n"
            "public class AuthController {\n"
            "    private UserRepository userRepository;\n"
            "}\n"
        ),
    }

    rep = await eng.verify(user_id="u1", files=files, project_name="hms", allow_network=False)
    by_name = {c["name"]: c for c in rep["checks"]}

    assert by_name["java_local_imports_resolve"]["passed"] is False
    assert "com.app.repository.UserRepository" in by_name["java_local_imports_resolve"]["detail"]

    assert by_name["java_optional_usage"]["passed"] is False
    assert "updateAppointment" in by_name["java_optional_usage"]["detail"]
    assert ".map" in by_name["java_optional_usage"]["detail"]

    assert by_name["spring_boot_cors"]["passed"] is False
    assert "AppointmentController.java" in by_name["spring_boot_cors"]["detail"]
    assert "AuthController.java" not in by_name["spring_boot_cors"]["detail"]


@pytest.mark.asyncio
async def test_java_global_cors_and_optional_return_pass():
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=False))
    files = {
        "backend/pom.xml": (
            "<project><parent><groupId>org.springframework.boot</groupId>"
            "<artifactId>spring-boot-starter-parent</artifactId><version>3.2.5</version></parent>"
            "<dependencies><dependency><artifactId>spring-boot-starter-web</artifactId></dependency></dependencies></project>"
        ),
        "backend/src/main/resources/application.properties": "server.port=8080\n",
        "backend/src/main/java/com/app/config/CorsConfig.java": (
            "package com.app.config;\n"
            "import org.springframework.web.servlet.config.annotation.*;\n"
            "public class CorsConfig implements WebMvcConfigurer {\n"
            "    public void addCorsMappings(CorsRegistry r) { r.addMapping(\"/api/**\"); }\n"
            "}\n"
        ),
        "backend/src/main/java/com/app/model/Appointment.java": "package com.app.model;\npublic class Appointment {}\n",
        "backend/src/main/java/com/app/service/AppointmentService.java": (
            "package com.app.service;\n"
            "import com.app.model.Appointment;\n"
            "import java.util.Optional;\n"
            "public class AppointmentService {\n"
            "    public Optional<Appointment> updateAppointment(Long id, Appointment d) { return Optional.of(d); }\n"
            "}\n"
        ),
        "backend/src/main/java/com/app/controller/AppointmentController.java": (
            "package com.app.controller;\n"
            "import com.app.model.Appointment;\n"
            "import com.app.service.AppointmentService;\n"
            "import org.springframework.http.ResponseEntity;\n"
            "import org.springframework.web.bind.annotation.*;\n"
            "@RestController\n@RequestMapping(\"/api/appointments\")\n"
            "public class AppointmentController {\n"
            "    private AppointmentService appointmentService;\n"
            "    @PutMapping(\"/{id}\")\n"
            "    public ResponseEntity<Appointment> update(@PathVariable Long id, @RequestBody Appointment a) {\n"
            "        return appointmentService.updateAppointment(id, a).map(ResponseEntity::ok).orElse(ResponseEntity.notFound().build());\n"
            "    }\n"
            "}\n"
        ),
    }

    rep = await eng.verify(user_id="u1", files=files, project_name="hms-ok", allow_network=False)
    by_name = {c["name"]: c for c in rep["checks"]}
    assert by_name["java_local_imports_resolve"]["passed"] is True
    assert by_name["java_optional_usage"]["passed"] is True
    assert by_name["spring_boot_cors"]["passed"] is True


# ---------------------------------------------------------------------------
# 3. project_builder.py — API Contract Verification (including both HMS ZIPs)
# ---------------------------------------------------------------------------

def test_api_contract_catches_double_prefix_field_drift_and_axios_response_inline():
    stack = detect_project_stack("Create a Hospital Management System using React and Spring Boot")
    files = {
        "backend/src/main/java/com/app/model/Patient.java": (
            "package com.app.model;\n@Entity\npublic class Patient {\n"
            "    private Long id;\n    private String firstName;\n    private String lastName;\n    private String email;\n}\n"
        ),
        "backend/src/main/java/com/app/controller/AppointmentController.java": (
            "@RestController\n@RequestMapping(\"/api/appointments\")\n"
            "public class AppointmentController { @GetMapping public String all() { return \"[]\"; } }\n"
        ),
        "frontend/src/services/api.js": (
            "import axios from 'axios';\n"
            "const api = axios.create({ baseURL: 'http://localhost:8080/api' });\n"
            "export const getPatients = () => api.get('/patients');\n"
            "export default api;\n"
        ),
        "frontend/src/pages/AppointmentList.jsx": (
            "import api from '../services/api';\n"
            "export default function AppointmentList() { api.get('/api/appointments'); return null; }\n"
        ),
        "frontend/src/pages/PatientForm.jsx": (
            "import React, { useState } from 'react';\n"
            "export default function PatientForm() {\n"
            "  const [patient, setPatient] = useState({ name: '', age: '' });\n"
            "  return <div>{patient.name}</div>;\n"
            "}\n"
        ),
        "frontend/src/pages/Dashboard.jsx": (
            "import React, { useEffect, useState } from 'react';\n"
            "import { getPatients } from '../services/api';\n"
            "export default function Dashboard() {\n"
            "  const [patients, setPatients] = useState([]);\n"
            "  useEffect(() => { (async () => { const data = await getPatients(); setPatients(data); })(); }, []);\n"
            "  return <ul>{patients.map((p) => <li key={p.id}>{p.id}</li>)}</ul>;\n"
            "}\n"
        ),
    }

    res = check_frontend_backend_contract(files, stack)
    assert res["passed"] is False
    assert any(d["resolved_path"] == "/api/api/appointments" for d in res["double_prefix_calls"])
    assert "/api/api/appointments" in res["unmatched_frontend_calls"]
    assert any(f["entity"] == "patient" and f["field"] == "name" for f in res["field_mismatches"])
    assert any(r["function"] == "getPatients" for r in res["response_handling_issues"])

    # Verify _apply_api_contract_check computes a real fingerprint and populates targeted_files
    rep = {"stages": {"static": "PASSED"}, "checks": [], "issues": [], "diagnosis": {"findings": []}}
    updated = _apply_api_contract_check(rep, files, stack)
    assert updated["overall_status"] == "FAILED"
    assert updated["diagnosis"]["fingerprint"]
    assert "frontend/src/pages/AppointmentList.jsx" in updated["diagnosis"]["targeted_files"]
    assert "frontend/src/pages/Dashboard.jsx" in updated["diagnosis"]["targeted_files"]


def test_real_hms_zip_1_axios_response_misuse_detected():
    files = _load_zip_files("93000394f13f42ec90efb635667a2871.zip")
    if not files:
        pytest.skip("HMS ZIP 1 not present in local storage")
    stack = detect_project_stack("Create a Hospital Management System using React and Spring Boot")
    res = check_frontend_backend_contract(files, stack)
    assert res["passed"] is False
    assert any(
        r["file"].endswith("Dashboard.jsx") and r["function"] == "getPatients"
        for r in res["response_handling_issues"]
    )


@pytest.mark.asyncio
async def test_real_hms_zip_2_catches_java_and_api_contract_defects():
    files = _load_zip_files("3a9d4116550447da841891d11547f6ba.zip")
    if not files:
        pytest.skip("HMS ZIP 2 not present in local storage")
    stack = detect_project_stack("Create a Hospital Management System using React and Spring Boot")

    # 1. API contract checks
    res = check_frontend_backend_contract(files, stack)
    assert res["passed"] is False
    assert any(d["resolved_path"] == "/api/api/appointments" for d in res["double_prefix_calls"])
    assert any(f["entity"] == "patient" and f["field"] in ("name", "age", "gender") for f in res["field_mismatches"])
    assert any(f["entity"] == "appointment" and f["field"] in ("date", "notes", "patientId", "doctorId") for f in res["field_mismatches"])

    # 2. Java verification checks
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=False))
    rep = await eng.verify(user_id="u1", files=files, project_name="hms-zip2", allow_network=False)
    by_name = {c["name"]: c for c in rep["checks"]}
    assert by_name["java_local_imports_resolve"]["passed"] is False
    assert "UserRepository" in by_name["java_local_imports_resolve"]["detail"]
    assert by_name["java_optional_usage"]["passed"] is False
    assert "updateAppointment" in by_name["java_optional_usage"]["detail"]
    # Application.java in HMS ZIP 2 defines a valid global WebMvcConfigurer addCorsMappings bean
    assert by_name["spring_boot_cors"]["passed"] is True

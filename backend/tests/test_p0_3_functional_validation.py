"""P0-3: Functional Requirement Validation regression tests.

Covers negative fixtures modeled directly on the actual HMS 48-file defects:
- Read-only Patient page (no create/update form).
- Missing PUT endpoint on DoctorController.
- Missing registration endpoint & UI.
- Plaintext password comparison.
- Password exposed in API response (raw User entity without @JsonIgnore).
- Hardcoded dummy-token fake authentication.
- Unused API exports (authService.login, patientService.update).
- Disconnected service/repository.
- Empty/return-null update() stub in PatientService.
- NOT_VERIFIABLE status for unsupported backend runtime (never coerced to PASS).

Plus positive fixtures with complete CRUD, BCrypt auth, DTO/JsonIgnore,
protected routes, loading/error/empty states, and full cross-file wiring.
"""

import pytest

from app.agent.autonomous import _build_targeted_repair_prompt, evaluate_completion_gate
from app.agent.project_builder import (
    detect_project_stack,
    extract_structured_requirements,
    validate_functional_requirements,
    validate_generated_modules,
)


_HMS_GOAL = """Create a complete Hospital Management System using React + Vite, Java Spring Boot and SQLite.

Include:
1. Patient management with complete CRUD.
2. Patient registration and login with password hashing and protected routes.
"""


def _make_positive_hms_files() -> dict[str, str]:
    return {
        "backend/pom.xml": "<project><artifactId>hms</artifactId></project>",
        "backend/src/main/resources/application.properties": "spring.datasource.url=jdbc:sqlite:hospital.db",
        "backend/src/main/java/com/app/Application.java": "package com.app;\npublic class Application {}",
        "backend/src/main/java/com/app/config/SecurityConfig.java": (
            "package com.app.config;\n"
            "public class SecurityConfig {\n"
            "  public PasswordEncoder passwordEncoder() { return new BCryptPasswordEncoder(); }\n"
            "  public SecurityFilterChain securityFilterChain() { return null; }\n"
            "}\n"
        ),
        "backend/src/main/java/com/app/model/User.java": (
            "package com.app.model;\n"
            "import com.fasterxml.jackson.annotation.JsonIgnore;\n"
            "public class User {\n"
            "  private Long id;\n"
            "  private String username;\n"
            "  @JsonIgnore\n"
            "  private String password;\n"
            "}\n"
        ),
        "backend/src/main/java/com/app/repository/UserRepository.java": (
            "package com.app.repository;\npublic interface UserRepository {}"
        ),
        "backend/src/main/java/com/app/controller/AuthController.java": (
            "package com.app.controller;\n"
            "@RestController\n@RequestMapping(\"/api/auth\")\n"
            "public class AuthController {\n"
            "  private final UserRepository userRepository;\n"
            "  private final PasswordEncoder passwordEncoder;\n"
            "  @PostMapping(\"/login\")\n"
            "  public ResponseEntity<?> login(@RequestBody LoginReq req) {\n"
            "    return passwordEncoder.matches(req.pw, user.getPassword()) ? ResponseEntity.ok(dto) : ResponseEntity.status(401).build();\n"
            "  }\n"
            "  @PostMapping(\"/register\")\n"
            "  public ResponseEntity<?> register(@RequestBody RegReq req) {\n"
            "    user.setPassword(passwordEncoder.encode(req.pw));\n"
            "    return ResponseEntity.ok(userRepository.save(user));\n"
            "  }\n"
            "}\n"
        ),
        "backend/src/main/java/com/app/model/Patient.java": (
            "package com.app.model;\npublic class Patient { private Long id; private String name; }"
        ),
        "backend/src/main/java/com/app/repository/PatientRepository.java": (
            "package com.app.repository;\npublic interface PatientRepository {}"
        ),
        "backend/src/main/java/com/app/service/PatientService.java": (
            "package com.app.service;\n"
            "public class PatientService {\n"
            "  private final PatientRepository repository;\n"
            "  public List<Patient> findAll() { return repository.findAll(); }\n"
            "  public Patient save(Patient p) { return repository.save(p); }\n"
            "  public Patient update(Long id, Patient d) {\n"
            "    Patient p = repository.findById(id).orElseThrow(() -> new RuntimeException(\"Not found\"));\n"
            "    p.setName(d.getName());\n"
            "    return repository.save(p);\n"
            "  }\n"
            "  public void deleteById(Long id) { repository.deleteById(id); }\n"
            "}\n"
        ),
        "backend/src/main/java/com/app/controller/PatientController.java": (
            "package com.app.controller;\n"
            "@RestController\n@RequestMapping(\"/api/patients\")\n"
            "public class PatientController {\n"
            "  private final PatientService service;\n"
            "  @GetMapping\n  public List<Patient> getAll() { return service.findAll(); }\n"
            "  @PostMapping\n  public Patient create(@RequestBody Patient p) { return service.save(p); }\n"
            "  @PutMapping(\"/{id}\")\n  public Patient update(@PathVariable Long id, @RequestBody Patient p) { return service.update(id, p); }\n"
            "  @DeleteMapping(\"/{id}\")\n  public void delete(@PathVariable Long id) { service.deleteById(id); }\n"
            "}\n"
        ),
        "frontend/src/services/api.js": (
            "import axios from 'axios';\n"
            "const api = axios.create({ baseURL: 'http://localhost:8080/api' });\n"
            "export const authService = {\n"
            "  login: (c) => api.post('/auth/login', c),\n"
            "  register: (d) => api.post('/auth/register', d),\n"
            "};\n"
            "export const patientService = {\n"
            "  getAll: () => api.get('/patients'),\n"
            "  create: (d) => api.post('/patients', d),\n"
            "  update: (id, d) => api.put(`/patients/${id}`, d),\n"
            "  delete: (id) => api.delete(`/patients/${id}`),\n"
            "};\n"
        ),
        "frontend/src/components/ProtectedRoute.jsx": (
            "import { Navigate } from 'react-router-dom';\n"
            "export default function ProtectedRoute({ children, user }) {\n"
            "  return user ? children : <Navigate to='/login' />;\n"
            "}\n"
        ),
        "frontend/src/pages/LoginPage.jsx": (
            "import { authService } from '../services/api';\n"
            "export default function LoginPage() {\n"
            "  const handleSubmit = async (e) => { e.preventDefault(); await authService.login({ u, p }); };\n"
            "  return <form onSubmit={handleSubmit}><button>Login</button></form>;\n"
            "}\n"
        ),
        "frontend/src/pages/RegisterPage.jsx": (
            "import { authService } from '../services/api';\n"
            "export default function RegisterPage() {\n"
            "  const handleSubmit = async (e) => { e.preventDefault(); await authService.register({ u, p }); };\n"
            "  return <form onSubmit={handleSubmit}><button>Register</button></form>;\n"
            "}\n"
        ),
        "frontend/src/pages/PatientPage.jsx": (
            "import { useEffect, useState } from 'react';\n"
            "import { patientService } from '../services/api';\n"
            "export default function PatientPage() {\n"
            "  const [patients, setPatients] = useState([]);\n"
            "  const [loading, setLoading] = useState(false);\n"
            "  const [error, setError] = useState('');\n"
            "  const [editingId, setEditingId] = useState(null);\n"
            "  const load = async () => { try { setLoading(true); const r = await patientService.getAll(); setPatients(r.data); } catch (e) { setError('Failed'); } finally { setLoading(false); } };\n"
            "  useEffect(() => { load(); }, []);\n"
            "  const handleSubmit = async (e) => { e.preventDefault(); if (editingId) { await patientService.update(editingId, {}); } else { await patientService.create({}); } load(); };\n"
            "  const handleEdit = (p) => setEditingId(p.id);\n"
            "  const handleDelete = async (id) => { await patientService.delete(id); load(); };\n"
            "  if (loading) return <p>Loading...</p>;\n"
            "  return <div>{error && <p>{error}</p>}<form onSubmit={handleSubmit}><button>Save</button></form>{patients.length === 0 ? <p>No patients found</p> : patients.map(p => <div key={p.id}><button onClick={() => handleEdit(p)}>Edit</button><button onClick={() => handleDelete(p.id)}>Delete</button></div>)}</div>;\n"
            "}\n"
        ),
        "frontend/src/App.jsx": (
            "export default function App() { return <div />; }\n"
        ),
    }


def _find_result(res: dict, capability: str, module: str = None) -> dict:
    for item in res["results"]:
        if item["capability"] == capability and (module is None or item["module"] == module):
            return item
    raise AssertionError(f"Capability '{capability}' (module={module}) not found in {res['results']}")


def test_positive_complete_crud_and_auth_passes_all_checks():
    stack = detect_project_stack(_HMS_GOAL)
    reqs = extract_structured_requirements(_HMS_GOAL, stack)
    res = validate_functional_requirements(_make_positive_hms_files(), _HMS_GOAL, stack, requirements=reqs)
    assert res["valid"] is True, f"Expected valid, got issues: {res['issues']}"
    assert res["summary"]["fail"] == 0
    assert res["summary"]["not_verifiable"] == 0
    for r in res["results"]:
        assert set(r.keys()) == {"requirement", "module", "capability", "source_files", "status", "reason"}
        assert r["status"] == "PASS"


def test_negative_hms_48_defects_all_caught():
    files = _make_positive_hms_files()
    # 1. Read-only Patient page (missing create form, update, delete, loading/error/empty states)
    files["frontend/src/pages/PatientPage.jsx"] = (
        "import { useEffect, useState } from 'react';\n"
        "import { patientService } from '../services/api';\n"
        "export default function PatientPage() {\n"
        "  const [patients, setPatients] = useState([]);\n"
        "  useEffect(() => { patientService.getAll().then(r => setPatients(r.data)); }, []);\n"
        "  return <table><tbody>{patients.map(p => <tr key={p.id}><td>{p.name}</td></tr>)}</tbody></table>;\n"
        "}\n"
    )
    # 2. Missing PUT endpoint on PatientController
    files["backend/src/main/java/com/app/controller/PatientController.java"] = (
        "package com.app.controller;\n"
        "@RestController\n@RequestMapping(\"/api/patients\")\n"
        "public class PatientController {\n"
        "  private final PatientService service;\n"
        "  @GetMapping\n  public List<Patient> getAll() { return service.findAll(); }\n"
        "  @PostMapping\n  public Patient create(@RequestBody Patient p) { return service.save(p); }\n"
        "  @DeleteMapping(\"/{id}\")\n  public void delete(@PathVariable Long id) { service.deleteById(id); }\n"
        "}\n"
    )
    # 3. Missing registration endpoint & plaintext password compare & exposed password
    files["backend/src/main/java/com/app/model/User.java"] = (
        "package com.app.model;\npublic class User { private Long id; private String username; private String password; }"
    )
    files["backend/src/main/java/com/app/controller/AuthController.java"] = (
        "package com.app.controller;\n"
        "@RestController\n@RequestMapping(\"/api/auth\")\n"
        "public class AuthController {\n"
        "  @PostMapping(\"/login\")\n"
        "  public ResponseEntity<?> login(@RequestBody Map<String,String> c) {\n"
        "    if (user.isPresent() && user.get().getPassword().equals(pw)) { return ResponseEntity.ok(user.get()); }\n"
        "    return ResponseEntity.status(401).build();\n"
        "  }\n"
        "}\n"
    )
    # 4. Fake dummy-token and unused login API call + missing RegisterPage
    del files["frontend/src/pages/RegisterPage.jsx"]
    files["frontend/src/pages/LoginPage.jsx"] = (
        "export default function LoginPage() { localStorage.setItem('token', 'dummy-token'); return <form />; }"
    )
    # 5. Disconnected PatientService (never calls repository)
    files["backend/src/main/java/com/app/service/PatientService.java"] = (
        "package com.app.service;\n"
        "public class PatientService {\n"
        "  public List<Patient> findAll() { return List.of(); }\n"
        "}\n"
    )

    stack = detect_project_stack(_HMS_GOAL)
    reqs = extract_structured_requirements(_HMS_GOAL, stack)
    res = validate_functional_requirements(files, _HMS_GOAL, stack, requirements=reqs)
    assert res["valid"] is False

    assert _find_result(res, "frontend.crud.create", "patient")["status"] == "FAIL"
    assert _find_result(res, "frontend.crud.update", "patient")["status"] == "FAIL"
    assert _find_result(res, "frontend.crud.delete", "patient")["status"] == "FAIL"
    assert _find_result(res, "frontend.crud.states", "patient")["status"] == "FAIL"
    assert _find_result(res, "backend.crud.update", "patient")["status"] == "FAIL"
    assert _find_result(res, "wiring.service_repository", "patient")["status"] == "FAIL"
    assert _find_result(res, "auth.register.backend", "auth")["status"] == "FAIL"
    assert _find_result(res, "auth.register.frontend", "auth")["status"] == "FAIL"
    assert _find_result(res, "auth.login.frontend", "auth")["status"] == "FAIL"
    assert _find_result(res, "auth.password_hashing", "auth")["status"] == "FAIL"
    assert _find_result(res, "auth.no_password_exposure", "auth")["status"] == "FAIL"
    assert _find_result(res, "auth.no_fake_token", "auth")["status"] == "FAIL"
    assert _find_result(res, "wiring.api_exports_used", "wiring")["status"] == "FAIL"
    assert _find_result(res, "wiring.api_method_path_match", "wiring")["status"] == "FAIL"


def test_negative_return_null_update_stub_detected():
    files = _make_positive_hms_files()
    files["backend/src/main/java/com/app/service/PatientService.java"] = (
        "package com.app.service;\n"
        "public class PatientService {\n"
        "  private final PatientRepository repository;\n"
        "  public List<Patient> findAll() { return repository.findAll(); }\n"
        "  public Patient save(Patient p) { return repository.save(p); }\n"
        "  public Patient update(Long id, Patient d) {\n"
        "    if (repository.findById(id).isPresent()) { return repository.save(d); }\n"
        "    return null;\n"
        "  }\n"
        "  public void deleteById(Long id) { repository.deleteById(id); }\n"
        "}\n"
    )
    stack = detect_project_stack(_HMS_GOAL)
    reqs = extract_structured_requirements(_HMS_GOAL, stack)
    res = validate_functional_requirements(files, _HMS_GOAL, stack, requirements=reqs)
    assert res["valid"] is False
    upd = _find_result(res, "backend.crud.update.service", "patient")
    assert upd["status"] == "FAIL"
    assert "returns null" in upd["reason"]


def test_not_verifiable_never_treated_as_pass():
    goal = "Create a Hospital system with Rust backend and React frontend.\n- Patient management with complete CRUD."
    stack = {"has_backend": True, "has_frontend": True, "backend": "rust-web", "frontend": "react-vite", "is_fullstack": True}
    reqs = extract_structured_requirements(goal, stack)
    res = validate_functional_requirements({}, goal, stack, requirements=reqs)
    assert res["valid"] is False
    be_res = _find_result(res, "backend.crud", "patient")
    assert be_res["status"] == "NOT_VERIFIABLE"


def test_repair_prompt_and_completion_gate_integrate_functional_failures():
    files = _make_positive_hms_files()
    del files["frontend/src/pages/RegisterPage.jsx"]
    stack = detect_project_stack(_HMS_GOAL)
    req_val = validate_generated_modules(files, _HMS_GOAL, stack)
    assert req_val["valid"] is False
    assert req_val["functional_validation"]["valid"] is False

    report = {
        "overall_status": "PARTIALLY VERIFIED",
        "passed": True,
        "stages": {"static": "PASSED"},
        "issues": [],
        "requirement_validation": req_val,
        "completeness_summary": {},
    }
    blockers = evaluate_completion_gate(report, goal=_HMS_GOAL, generated_files=files, stack=stack)
    assert any("Functional requirement check failed" in b for b in blockers)

    repair_prompt = _build_targeted_repair_prompt(
        _HMS_GOAL,
        report,
        files,
        attempt=1,
        max_attempts=2,
    )
    assert "Failed functional requirement checks" in repair_prompt
    assert "auth.register.frontend" in repair_prompt


@pytest.mark.parametrize(
    "field_decl,call_expr,expected_status",
    [
        # Valid conventional Spring Boot field names & wiring
        ("private final PatientService patientService;", "return patientService.findAll();", "PASS"),
        ("private final PatientService studentService;", "return this.studentService.findAll();", "PASS"),
        ("private final PatientService patientSvc;", "return patientSvc.findAll();", "PASS"),
        ("private final PatientRepository patientRepo;", "return patientRepo.findAll();", "PASS"),
        ("private final PatientService service;", "return service.findAll();", "PASS"),
        # Invalid / fake / mock / unrelated / undeclared wiring MUST FAIL
        ("private final FakePatientService fakeService;", "return fakeService.findAll();", "FAIL"),
        ("private final PatientService mockPatientService;", "return mockPatientService.findAll();", "FAIL"),
        ("private final PatientService dummyService;", "return dummyService.findAll();", "FAIL"),
        ("private final PatientService patientService;", "return otherService.findAll();", "FAIL"),
        ("private final PatientService patientService;", "return patientService.toString();", "FAIL"),
        ("private final PatientService patientService;", "logger.info(\"ok\"); return ResponseEntity.ok(\"[]\");", "FAIL"),
        ("private final String helper;", "return helper.trim();", "FAIL"),
    ],
)
def test_java_controller_service_wiring_field_conventions(field_decl, call_expr, expected_status):
    files = _make_positive_hms_files()
    files["backend/src/main/java/com/app/controller/PatientController.java"] = (
        "package com.app.controller;\n"
        "@RestController\n@RequestMapping(\"/api/patients\")\n"
        "public class PatientController {\n"
        f"  {field_decl}\n"
        "  @GetMapping\n"
        f"  public Object getAll() {{ {call_expr} }}\n"
        "  @PostMapping\n"
        "  public Object create(@RequestBody Patient p) { return patientService.save(p); }\n"
        "  @PutMapping(\"/{id}\")\n"
        "  public Object update(@PathVariable Long id, @RequestBody Patient p) { return patientService.update(id, p); }\n"
        "  @DeleteMapping(\"/{id}\")\n"
        "  public void delete(@PathVariable Long id) { patientService.deleteById(id); }\n"
        "}\n"
    )
    stack = detect_project_stack(_HMS_GOAL)
    reqs = extract_structured_requirements(_HMS_GOAL, stack)
    res = validate_functional_requirements(files, _HMS_GOAL, stack, requirements=reqs)
    read_res = _find_result(res, "backend.crud.read", "patient")
    assert read_res["status"] == expected_status, f"{field_decl} | {call_expr} -> {read_res}"

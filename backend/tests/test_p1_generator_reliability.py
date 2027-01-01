"""P1 Project Generator reliability regression tests.

Covers:
1. Numbered feature extraction (including the actual Hospital Management System prompt).
2. Complete vertical-slice validation, orphan model detection, and AuthController -> UserRepository check.
3. Read-only audit / inspection / review / negative-instruction intent guards (exact misclassified prompt).
4. Interface summary capturing JS object-literal service methods, Axios baseURL, and .data convention.
5. Gradle manifest dependency ordering in _dependency_sort_targets().
"""

from app.agent.project_builder import (
    _dependency_sort_targets,
    _summarize_existing_interfaces,
    build_batch_prompt,
    detect_project_stack,
    extract_requested_modules,
    validate_blueprint_for_stack,
)
from app.router.classifier import is_full_project_goal


_ACTUAL_HMS_PROMPT = """Create a complete Hospital Management System using React (Vite), Java Spring Boot, and SQLite.

First, understand the requirements and plan the project structure.

**Backend (Spring Boot):**
- Java 17+
- Spring Boot
- REST API architecture
- SQLite database integration
- Entity, Repository, Service, and Controller layers
- DTOs and validation
- Authentication and authorization
- Proper application configuration
- Maven `pom.xml`

**Frontend (React + Vite):**
- React components and pages
- React Router
- API integration using Axios
- Login and registration
- Dashboard
- Responsive CSS design

**Features:**
1. Dashboard
2. Patient management (CRUD)
3. Doctor management (CRUD)
4. Appointment management (CRUD)
5. Department management
6. User authentication

**Important requirements:**
- Create separate `backend/` and `frontend/` folders.
- Generate complete, functional source code.
- Connect frontend API calls to actual Spring Boot endpoints.
- Configure SQLite correctly and persist data.
- Implement proper entity relationships.
- Include all required dependencies and configuration.
- Ensure imports, exports, and API routes are correct.
- Do not generate empty files, placeholder functions, mock APIs, or duplicate build configurations.
- Do not skip required modules."""


_ACTUAL_MISCLASSIFIED_AUDIT_PROMPT = """Perform a complete, file-by-file implementation audit of the generated project `hospital-management-system-first`.

Inspect the actual source code, not just filenames or the verification report.

Check:

1. Patient CRUD: Create, Read, Update, Delete.
2. Doctor CRUD: Create, Read, Update, Delete.
3. Appointment CRUD: Create, Read, Update, Delete.
4. Department CRUD.
5. Authentication: Registration, login, password hashing and authorization.
6. SQLite: Correct driver, datasource configuration, entity mapping and persistent storage.
7. Backend: Entity, Repository, Service, Controller, DTO and validation implementations.
8. Frontend: All required pages, components, routing, forms and API integration.
9. API integration: Verify every frontend API call against an actual Spring Boot endpoint.
10. Entity relationships and foreign keys.
11. Dependencies, imports and configuration consistency.

For every feature, classify it as:
- COMPLETE
- PARTIALLY IMPLEMENTED
- MISSING
- INCORRECT

For each incomplete feature, identify the exact missing or incorrect files and explain what implementation is required.

Do not modify, regenerate, delete or overwrite any files.

Do not claim a feature works merely because its filename exists.

Finish with an overall implementation completeness assessment."""


def test_numbered_feature_extraction_on_actual_hms_prompt():
    mods = extract_requested_modules(_ACTUAL_HMS_PROMPT)
    tokens = {m["token"] for m in mods}
    for expected in ("patient", "doctor", "appointment", "department"):
        assert expected in tokens, f"Missing '{expected}' in extracted modules: {mods}"
    # Ensure tech bullets / noise are NOT misclassified as domain modules
    for noise in ("java", "maven", "dto", "axios", "rest", "responsive", "pom"):
        assert noise not in tokens, f"Tech term '{noise}' leaked into modules: {mods}"


def test_vertical_slice_validation_rejects_hms_run1_skeleton_and_orphan_models():
    stack = detect_project_stack(_ACTUAL_HMS_PROMPT)
    # Exact 16-file blueprint from HMS Run 1 (d82d50e4)
    run1_bp = {
        "required_files": [
            {"path": "backend/pom.xml", "layer": "backend_core"},
            {"path": "backend/src/main/resources/application.properties", "layer": "backend_core"},
            {"path": "backend/src/main/java/com/app/Application.java", "layer": "backend_entry"},
            {"path": "backend/src/main/java/com/app/model/Patient.java", "layer": "backend_core"},
            {"path": "backend/src/main/java/com/app/model/Doctor.java", "layer": "backend_core"},
            {"path": "backend/src/main/java/com/app/repository/PatientRepository.java", "layer": "backend_core"},
            {"path": "backend/src/main/java/com/app/service/PatientService.java", "layer": "backend_services"},
            {"path": "backend/src/main/java/com/app/controller/PatientController.java", "layer": "backend_entry"},
            {"path": "frontend/package.json", "layer": "frontend_core"},
            {"path": "frontend/index.html", "layer": "frontend_core"},
            {"path": "frontend/src/main.jsx", "layer": "frontend_core"},
            {"path": "frontend/src/services/api.js", "layer": "frontend_core"},
            {"path": "frontend/src/pages/Dashboard.jsx", "layer": "frontend_ui"},
            {"path": "frontend/src/App.jsx", "layer": "frontend_ui"},
            {"path": "frontend/src/index.css", "layer": "frontend_ui"},
            {"path": "README.md", "layer": "docs"},
        ],
        "entry_points": {
            "backend": "backend/src/main/java/com/app/Application.java",
            "frontend": "frontend/src/main.jsx",
        },
    }
    val = validate_blueprint_for_stack(run1_bp, stack, goal=_ACTUAL_HMS_PROMPT)
    assert val["valid"] is False
    cats = set(val["missing_categories"])
    assert "missing_modules" in cats
    assert "orphan_models" in cats
    assert "missing_dependencies" in cats  # UserRepository missing for auth
    assert any("doctor.java" in p for p in val["orphan_models"])
    assert any("UserRepository" in iss for iss in val["issues"])


def test_vertical_slice_validation_rejects_incomplete_layer_and_missing_user_repo():
    stack = detect_project_stack("Create a Hospital Management System using React and Spring Boot with SQLite.")
    bp = {
        "required_files": [
            {"path": "backend/pom.xml", "layer": "backend_core"},
            {"path": "backend/src/main/resources/application.properties", "layer": "backend_core"},
            {"path": "backend/src/main/java/com/app/Application.java", "layer": "backend_entry"},
            {"path": "backend/src/main/java/com/app/model/Patient.java", "layer": "backend_core"},
            {"path": "backend/src/main/java/com/app/repository/PatientRepository.java", "layer": "backend_core"},
            {"path": "backend/src/main/java/com/app/service/PatientService.java", "layer": "backend_services"},
            {"path": "backend/src/main/java/com/app/controller/PatientController.java", "layer": "backend_entry"},
            {"path": "backend/src/main/java/com/app/model/Doctor.java", "layer": "backend_core"},
            {"path": "backend/src/main/java/com/app/repository/DoctorRepository.java", "layer": "backend_core"},
            {"path": "backend/src/main/java/com/app/service/DoctorService.java", "layer": "backend_services"},
            # DoctorController intentionally omitted!
            {"path": "backend/src/main/java/com/app/controller/AuthController.java", "layer": "backend_entry"},
            # UserRepository intentionally omitted!
            {"path": "frontend/package.json", "layer": "frontend_core"},
            {"path": "frontend/src/main.jsx", "layer": "frontend_core"},
            {"path": "frontend/src/services/api.js", "layer": "frontend_core"},
            {"path": "frontend/src/pages/PatientPage.jsx", "layer": "frontend_ui"},
            {"path": "frontend/src/pages/DoctorPage.jsx", "layer": "frontend_ui"},
            {"path": "frontend/src/App.jsx", "layer": "frontend_ui"},
        ],
        "entry_points": {
            "backend": "backend/src/main/java/com/app/Application.java",
            "frontend": "frontend/src/main.jsx",
        },
    }
    goal = (
        "Create a Hospital Management System using React and Spring Boot with SQLite.\n"
        "Features:\n1. Patient Management\n2. Doctor Management\n"
    )
    val = validate_blueprint_for_stack(bp, stack, goal=goal)
    assert val["valid"] is False
    assert "incomplete_slices" in val["missing_categories"]
    assert any("Doctor" in s and "controller" in s for s in val["incomplete_slices"])
    assert "missing_dependencies" in val["missing_categories"]
    assert any("UserRepository" in iss for iss in val["issues"])


def test_read_only_audit_and_negative_instructions_never_trigger_generation():
    assert is_full_project_goal(_ACTUAL_MISCLASSIFIED_AUDIT_PROMPT) is False
    assert is_full_project_goal(
        "Conduct a thorough review of the generated Student Portal codebase. Do not modify or overwrite any files."
    ) is False
    assert is_full_project_goal(
        "Audit the existing Spring Boot backend implementation and write a report."
    ) is False
    assert is_full_project_goal(
        "Build a Hospital Management System using React and Spring Boot. Do not regenerate or delete any files."
    ) is False

    # Normal project creation & implementation requests still trigger
    assert is_full_project_goal(_ACTUAL_HMS_PROMPT) is True
    assert is_full_project_goal("Create a todo app with React and FastAPI") is True


def test_interface_summary_captures_js_object_services_axios_baseurl_and_response_convention():
    files = {
        "frontend/src/services/api.js": (
            "import axios from 'axios';\n"
            "const api = axios.create({ baseURL: 'http://localhost:8080/api' });\n"
            "export const authService = {\n"
            "  login: (credentials) => api.post('/auth/login', credentials),\n"
            "  register: (userData) => api.post('/auth/register', userData),\n"
            "};\n"
            "export const patientService = {\n"
            "  getAll: () => api.get('/patients'),\n"
            "  getById: (id) => api.get(`/patients/${id}`),\n"
            "  create: (data) => api.post('/patients', data),\n"
            "  update: (id, data) => api.put(`/patients/${id}`, data),\n"
            "  delete: (id) => api.delete(`/patients/${id}`),\n"
            "};\n"
            "export default api;\n"
        ),
        "backend/src/main/java/com/app/model/Patient.java": (
            "package com.app.model;\n"
            "public class Patient {\n"
            "  private Long id;\n"
            "  private String firstName;\n"
            "  private String lastName;\n"
            "  public Long getId() { return id; }\n"
            "}\n"
        ),
    }
    summary = _summarize_existing_interfaces(files)
    assert "axiosBaseURL='http://localhost:8080/api'" in summary
    assert "returns=AxiosResponse(use .data)" in summary
    assert "patientService.{getAll, getById, create, update, delete}" in summary
    assert "authService.{login, register}" in summary
    assert "firstName: String" in summary

    # Verify it propagates cleanly into build_batch_prompt
    prompt = build_batch_prompt(
        "Hospital app",
        detect_project_stack("Create HMS with React and Spring Boot"),
        {"required_files": [], "folders": [], "dependencies": {"python": [], "node": []}},
        {"key": "frontend_ui", "label": "Frontend UI", "target_files": ["frontend/src/pages/PatientForm.jsx"]},
        existing_files=list(files.keys()),
        existing_file_contents=files,
    )
    assert "patientService.{getAll, getById, create, update, delete}" in prompt
    assert "axiosBaseURL='http://localhost:8080/api'" in prompt


def test_gradle_dependency_sorting_orders_build_files_first():
    targets = [
        "backend/src/main/java/com/app/model/Patient.java",
        "backend/src/main/resources/application.yaml",
        "backend/src/main/java/com/app/dto/PatientDto.java",
        "backend/settings.gradle",
        "backend/build.gradle",
    ]
    ordered = _dependency_sort_targets("backend_core", targets)
    assert ordered[:2] == ["backend/build.gradle", "backend/settings.gradle"]
    assert ordered[2] == "backend/src/main/resources/application.yaml"
    assert ordered[3] == "backend/src/main/java/com/app/model/Patient.java"
    assert ordered[4] == "backend/src/main/java/com/app/dto/PatientDto.java"

    kts_ordered = _dependency_sort_targets(
        "config",
        ["README.md", "settings.gradle.kts", "build.gradle.kts"],
    )
    assert kts_ordered[:2] == ["build.gradle.kts", "settings.gradle.kts"]

"""Self-healing interface-contract forwarding & cross-file static verification tests."""

import pytest

from app.agent.autonomous import evaluate_completion_gate
from app.agent.project_builder import _summarize_existing_interfaces, build_batch_prompt
from app.sandbox.universal_verifier import (
    STATUS_FAILED,
    STATUS_PASSED,
    UniversalVerificationEngine,
)
from tests.test_universal_verifier import MockDockerRunner


def test_build_batch_prompt_forwards_exact_java_python_and_js_interfaces():
    existing = {
        "backend/src/main/java/com/app/model/Patient.java": (
            "package com.app.model;\n"
            "public class Patient {\n"
            "    private Long id;\n"
            "    private String name;\n"
            "    private String email;\n"
            "    public Long getId() { return id; }\n"
            "    public String getName() { return name; }\n"
            "}\n"
        ),
        "backend/app/services/product_service.py": (
            "class ProductService:\n"
            "    def list_products(self): return []\n"
            "def health(): return True\n"
        ),
        "frontend/src/contexts/AppContext.jsx": (
            "export const AppContext = {};\n"
            "export function AppProvider({ children }) { return children; }\n"
        ),
    }
    summary = _summarize_existing_interfaces(existing)
    assert "type=Patient" in summary
    assert "fields=[id: Long, name: String, email: String]" in summary
    assert "getName() -> String" in summary
    assert "ProductService(list_products)" in summary
    assert "named=[AppContext, AppProvider]" in summary

    prompt = build_batch_prompt(
        "Hospital app",
        {"slug": "hosp", "languages": ["java"], "frontend": "react-vite", "backend": "spring-boot", "databases": ["mysql"], "ai_ml": []},
        {"required_files": [], "folders": [], "dependencies": {"python": [], "node": []}},
        {"key": "backend_services", "label": "Backend services", "target_files": ["backend/src/main/java/com/app/service/HospitalService.java"]},
        existing_files=list(existing.keys()),
        existing_file_contents=existing,
    )
    assert "EXACT INTERFACES OF ALREADY-GENERATED FILES" in prompt
    assert "getName()" in prompt
    assert "ONLY reference these exact fields, methods, and exports" in prompt


@pytest.mark.asyncio
async def test_java_cross_file_references_catches_hospital_bugs_and_passes_when_fixed():
    broken = {
        "backend/pom.xml": "<project><dependencies><dependency><artifactId>spring-boot-starter-web</artifactId></dependency></dependencies></project>",
        "backend/src/main/resources/application.properties": "spring.datasource.url=jdbc:mysql://localhost:3306/hospital_db\n",
        "backend/src/main/java/com/app/model/Patient.java": (
            "package com.app.model;\n"
            "public class Patient {\n"
            "  private Long id;\n"
            "  private String name;\n"
            "  public Long getId() { return id; }\n"
            "  public String getName() { return name; }\n"
            "  public void setName(String name) { this.name = name; }\n"
            "}\n"
        ),
        "backend/src/main/java/com/app/repository/PatientRepository.java": (
            "package com.app.repository;\n"
            "public interface PatientRepository extends JpaRepository<Patient, Long> {}\n"
        ),
        "backend/src/main/java/com/app/service/HospitalService.java": (
            "package com.app.service;\n"
            "public class HospitalService {\n"
            "  private PatientRepository patientRepository;\n"
            "  public Patient updatePatient(Long id, Patient patientDetails) {\n"
            "    Patient patient = patientRepository.findById(id).orElse(null);\n"
            "    patient.setAge(patientDetails.getAge());\n"
            "    return patientRepository.save(patient);\n"
            "  }\n"
            "}\n"
        ),
        "backend/src/main/java/com/app/controller/HospitalController.java": (
            "package com.app.controller;\n"
            "@RestController\n"
            "public class HospitalController {\n"
            "  private HospitalService hospitalService;\n"
            "  public Object search(String q) { return hospitalService.searchPatients(q); }\n"
            "}\n"
        ),
    }
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=False))
    rep_bad = await eng.verify(user_id="u1", files=broken, project_name="hosp-bad")
    assert rep_bad["overall_status"] == "FAILED"
    by_name = {c["name"]: c for c in rep_bad["checks"]}
    assert by_name["java_cross_file_references"]["passed"] is False
    assert "Patient.setAge" in by_name["java_cross_file_references"]["detail"]
    assert "Patient.getAge" in by_name["java_cross_file_references"]["detail"]
    assert "HospitalService.searchPatients" in by_name["java_cross_file_references"]["detail"]
    assert by_name["spring_datasource_config"]["passed"] is False
    assert by_name["spring_datasource_config"]["required"] is True
    assert evaluate_completion_gate(rep_bad)
    assert rep_bad["diagnosis"]["can_auto_repair"] is True

    # Fixed version passes cleanly (and JpaRepository built-in + derived methods pass!)
    fixed = dict(broken)
    fixed["backend/src/main/resources/application.properties"] = (
        "spring.datasource.url=${SPRING_DATASOURCE_URL:jdbc:h2:mem:hospital_db}\n"
    )
    fixed["backend/src/main/java/com/app/model/Patient.java"] = (
        "package com.app.model;\n"
        "public class Patient {\n"
        "  private Long id;\n  private String name;\n  private Integer age;\n"
        "  public Long getId() { return id; }\n"
        "  public String getName() { return name; }\n"
        "  public void setName(String name) { this.name = name; }\n"
        "  public Integer getAge() { return age; }\n"
        "  public void setAge(Integer age) { this.age = age; }\n"
        "}\n"
    )
    fixed["backend/src/main/java/com/app/service/HospitalService.java"] = (
        "package com.app.service;\n"
        "public class HospitalService {\n"
        "  private PatientRepository patientRepository;\n"
        "  public Patient updatePatient(Long id, Patient patientDetails) {\n"
        "    Patient patient = patientRepository.findById(id).orElse(null);\n"
        "    patient.setAge(patientDetails.getAge());\n"
        "    return patientRepository.save(patient);\n"
        "  }\n"
        "  public Object searchPatients(String q) { return patientRepository.findByNameContainingIgnoreCase(q); }\n"
        "}\n"
    )
    rep_ok = await eng.verify(user_id="u1", files=fixed, project_name="hosp-ok")
    ok_by_name = {c["name"]: c for c in rep_ok["checks"]}
    assert ok_by_name["java_cross_file_references"]["passed"] is True
    assert "spring_datasource_config" not in ok_by_name
    assert rep_ok["stages"]["static"] == STATUS_PASSED


@pytest.mark.asyncio
async def test_js_react_namespace_and_named_exports_verification():
    bad = {
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"18","react-dom":"18"},"devDependencies":{"vite":"5"},"scripts":{"build":"vite build"}}',
        "frontend/src/contexts/AppContext.jsx": (
            "import React, { createContext } from 'react';\n"
            "const AppContext = createContext(null);\n"
            "export function AppProvider({ children }) { return <AppContext.Provider value={{}}>{children}</AppContext.Provider>; }\n"
        ),
        "frontend/src/components/Navbar.jsx": (
            "import { useContext } from 'react';\n"
            "import { AppContext } from '../contexts/AppContext';\n"
            "export default function Navbar() { return useContext(AppContext) ? <nav /> : null; }\n"
        ),
        "frontend/src/pages/Home.jsx": "export default function Home() { return <div />; }\n",
        "frontend/src/App.jsx": (
            "import Navbar from './components/Navbar';\n"
            "const Home = React.lazy(() => import('./pages/Home'));\n"
            "export default function App() { return <><Navbar /><Home /></>; }\n"
        ),
    }
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=False))
    rep_bad = await eng.verify(user_id="u1", files=bad, project_name="js-bad")
    by_name = {c["name"]: c for c in rep_bad["checks"]}
    assert by_name["js_react_namespace_import"]["passed"] is False
    assert "App.jsx" in by_name["js_react_namespace_import"]["detail"]
    assert by_name["js_named_exports_match"]["passed"] is False
    assert "'AppContext' is not exported by frontend/src/contexts/AppContext.jsx" in by_name["js_named_exports_match"]["detail"]
    assert rep_bad["stages"]["static"] == STATUS_FAILED
    assert rep_bad["diagnosis"]["can_auto_repair"] is True

    # Fix both -> static verification passes cleanly!
    fixed = dict(bad)
    fixed["frontend/src/contexts/AppContext.jsx"] = fixed["frontend/src/contexts/AppContext.jsx"].replace(
        "const AppContext =", "export const AppContext ="
    )
    fixed["frontend/src/App.jsx"] = "import React from 'react';\n" + fixed["frontend/src/App.jsx"]
    rep_ok = await eng.verify(user_id="u1", files=fixed, project_name="js-ok")
    ok_by_name = {c["name"]: c for c in rep_ok["checks"]}
    assert "js_react_namespace_import" not in ok_by_name
    assert "js_named_exports_match" not in ok_by_name
    assert rep_ok["stages"]["static"] == STATUS_PASSED


def test_collect_repair_context_files_follows_python_local_and_relative_imports():
    from app.agent.autonomous import _collect_repair_context_files

    files = {
        "backend/app/database.py": "Base = object()\ndef get_db(): pass\n",
        "backend/app/models/entities.py": "class Course: pass\n",
        "backend/app/schemas/schemas.py": "class CourseCreate: pass\n",
        "backend/app/services/domain_service.py": (
            "from app.models.entities import Course\n"
            "from app.schemas.schemas import CourseCreate\n"
            "def get_all_courses(db): return []\n"
        ),
        "backend/app/routers/course.py": (
            "from app.database import get_db\n"
            "from app.schemas.schemas import CourseCreate\n"
            "from app.services.domain_service import get_all_courses\n"
            "from . import health\n"
        ),
        "backend/app/routers/health.py": "def health(): return {'ok': True}\n",
        "backend/app/routers/unrelated.py": "x = 1\n",
    }
    report = {
        "requirement_validation": {"affected_files": ["backend/app/routers/course.py"]},
        "failed_checks": [],
    }
    ctx_paths = [p for p, _ in _collect_repair_context_files(report, files)]
    assert ctx_paths[0] == "backend/app/routers/course.py"
    assert "backend/app/services/domain_service.py" in ctx_paths
    assert "backend/app/schemas/schemas.py" in ctx_paths
    assert "backend/app/database.py" in ctx_paths
    assert "backend/app/routers/health.py" in ctx_paths
    assert "backend/app/routers/unrelated.py" not in ctx_paths


def test_fastapi_backend_services_prompt_requires_full_crud_and_orm_field_alignment():
    prompt = build_batch_prompt(
        "Student Course Portal",
        {"slug": "student-portal", "languages": ["python"], "frontend": "react-vite", "backend": "fastapi", "databases": ["sqlite"], "ai_ml": []},
        {"required_files": [], "folders": [], "dependencies": {"python": [], "node": []}},
        {"key": "backend_services", "label": "Backend services", "target_files": ["backend/app/services/domain_service.py"]},
        existing_files=["backend/app/models/entities.py", "backend/app/schemas/schemas.py"],
        existing_file_contents={
            "backend/app/models/entities.py": "class Course:\n    id = None\n    title = None\n",
            "backend/app/schemas/schemas.py": "class CourseCreate:\n    title: str\n",
        },
    )
    assert "complete CRUD functions" in prompt
    assert "update" in prompt and "delete" in prompt
    assert "model_dump()" in prompt


@pytest.mark.asyncio
async def test_python_sqlalchemy_model_fields_catches_schema_unpack_mismatch():
    files = {
        "backend/requirements.txt": "fastapi\nuvicorn\nsqlalchemy\n",
        "backend/app/models/entities.py": (
            "from sqlalchemy import Column, Integer, String, Float\n"
            "from sqlalchemy.orm import declarative_base\n"
            "Base = declarative_base()\n"
            "class Course(Base):\n"
            "    __tablename__ = 'courses'\n"
            "    id = Column(Integer, primary_key=True)\n"
            "    title = Column(String)\n"
            "    instructor = Column(String)\n"
            "class Progress(Base):\n"
            "    __tablename__ = 'progress'\n"
            "    id = Column(Integer, primary_key=True)\n"
            "    percentage = Column(Float)\n"
        ),
        "backend/app/schemas/schemas.py": (
            "from pydantic import BaseModel\n"
            "class CourseBase(BaseModel):\n"
            "    title: str\n"
            "    credits: int\n"
            "class CourseCreate(CourseBase):\n"
            "    pass\n"
            "class ProgressCreate(BaseModel):\n"
            "    completed_percentage: float\n"
        ),
        "backend/app/services/domain_service.py": (
            "from app.models.entities import Course, Progress\n"
            "from app.schemas.schemas import CourseCreate, ProgressCreate\n"
            "def create_course(db, course: CourseCreate):\n"
            "    return Course(**course.dict())\n"
            "def create_progress(db, data: ProgressCreate):\n"
            "    return Progress(**data.model_dump())\n"
            "def create_course_excluded(db, course: CourseCreate):\n"
            "    return Course(**course.model_dump(exclude={'credits'}))\n"
        ),
    }
    eng = UniversalVerificationEngine(runner=MockDockerRunner(available=False))
    rep_bad = await eng.verify(user_id="u1", files=files, project_name="sa-bad")
    by_name = {c["name"]: c for c in rep_bad["checks"]}
    assert by_name["python_sqlalchemy_model_fields"]["passed"] is False
    detail = by_name["python_sqlalchemy_model_fields"]["detail"]
    assert "credits" in detail
    assert "completed_percentage" in detail
    assert "create_course_excluded" not in detail

    fixed = dict(files)
    fixed["backend/app/models/entities.py"] = (
        "from sqlalchemy import Column, Integer, String, Float\n"
        "from sqlalchemy.orm import declarative_base\n"
        "Base = declarative_base()\n"
        "class Course(Base):\n"
        "    __tablename__ = 'courses'\n"
        "    id = Column(Integer, primary_key=True)\n"
        "    title = Column(String)\n"
        "    credits = Column(Integer)\n"
        "class Progress(Base):\n"
        "    __tablename__ = 'progress'\n"
        "    id = Column(Integer, primary_key=True)\n"
        "    completed_percentage = Column(Float)\n"
    )
    rep_ok = await eng.verify(user_id="u1", files=fixed, project_name="sa-ok")
    ok_by_name = {c["name"]: c for c in rep_ok["checks"]}
    assert ok_by_name["python_sqlalchemy_model_fields"]["passed"] is True

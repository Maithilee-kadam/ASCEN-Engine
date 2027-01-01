import io
import zipfile
import pytest
from PIL import Image
from app.agent.orchestrator import AscenAgent, detect_tool_call_json
from app.agent.project_builder import (
    detect_project_stack,
    parse_multi_file_output,
    sanitize_relative_project_path,
    verify_project_files,
)
from app.core.exceptions import ProviderError, ValidationError
from app.database.models import Conversation, FileRecord
from app.integrations.base import ProviderImageResponse
from app.router.classifier import (
    classify_capability,
    classify_code_intent,
    extract_image_prompt,
    is_full_project_goal,
)
from app.router.omni_router import OmniRouter
from app.security.file_validation import resolve_user_storage_path, validate_image_bytes
from app.services.image_service import ImageService
from tests.conftest import MockAIProvider, register_and_login


def _make_png_bytes(color=(120, 80, 220), size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg_bytes(color=(40, 160, 90), size=(80, 60)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="JPEG")
    return buf.getvalue()


class SequentialImageProvider(MockAIProvider):
    """Returns distinct valid PNG bytes on every call for consecutive image tests."""

    def __init__(self, name="pollinations", *, configured=True, fail_error=None, raw_bytes=None):
        super().__init__(name, configured=configured, error=fail_error)
        self.raw_bytes = raw_bytes
        self.palette = [(220, 60, 90), (50, 130, 220), (80, 180, 100)]

    async def generate_image(self, prompt, model_id, width=768, height=768, timeout_seconds=60.0):
        idx = len(self.calls)
        self.calls.append({"type": "image", "prompt": prompt, "model_id": model_id})
        if self.error:
            raise self.error
        data = self.raw_bytes if self.raw_bytes is not None else _make_png_bytes(self.palette[idx % len(self.palette)])
        return ProviderImageResponse(
            image_bytes=data,
            mime_type="image/png",
            provider=self.name,
            model_id=model_id,
            latency_ms=12,
        )


def test_natural_language_image_classification_and_prompt_extraction():
    prompts = [
        "Generate a beautiful image of flowers.",
        "Generate another image of a beautiful mountain landscape.",
        "Generate a third image of a modern city.",
        "Create a realistic photo of a golden retriever.",
        "Draw me a cozy cabin in the snow.",
        "Make an illustration of a futuristic library.",
    ]
    for p in prompts:
        assert classify_capability(p) == "image_generation", f"Failed to classify: {p}"

    assert "flowers" in extract_image_prompt("Generate a beautiful image of flowers.").lower()
    assert "mountain landscape" in extract_image_prompt(
        "Generate another image of a beautiful mountain landscape."
    ).lower()
    assert "modern city" in extract_image_prompt("Generate a third image of a modern city.").lower()

    # Conceptual questions and code requests must NOT trigger image generation
    assert classify_capability("What is an image in HTML?") != "image_generation"
    assert classify_capability("Create a React component to display a photo gallery") == "code"


def test_image_prompts_with_software_nouns_never_route_to_project_generation():
    """Image prompts mentioning dashboard/app/system/React must stay image_generation."""
    from app.agent.coding_classifier import classify_coding_request
    from app.router.classifier import is_image_generation_request

    image_prompts = [
        "Generate a image modern futuristic AI technology dashboard design with a dark theme, glowing blue accents, clean cards, charts, and professional typography.",
        "Generate an image of a modern futuristic AI technology dashboard design with a dark theme, glowing blue accents, clean cards, charts, and professional typography.",
        "Generate a modern futuristic AI technology dashboard design image",
        "Generate a logo for my task management app",
        "Create a picture of a hospital management system dashboard",
        "Draw a dashboard UI mockup with charts",
        "Generate an image of a React web app dashboard",
    ]
    for p in image_prompts:
        assert is_image_generation_request(p) is True, f"Expected image request: {p}"
        assert classify_capability(p) == "image_generation", f"Wrong capability for: {p}"
        assert is_full_project_goal(p) is False, f"Image prompt hijacked as project goal: {p}"
        assert classify_coding_request(p).is_project_generation is False, f"Image prompt hijacked in coding classifier: {p}"

    # Prompt extraction must not leave broken fragments like "n image of..." or drop asset nouns
    extracted_an = extract_image_prompt(
        "Generate an image of a modern futuristic AI technology dashboard design with a dark theme."
    )
    assert extracted_an.lower().startswith("modern futuristic ai technology dashboard")
    assert "dashboard ui mockup with charts" in extract_image_prompt("Draw a dashboard UI mockup with charts").lower()
    assert "logo for my task management app" in extract_image_prompt("Generate a logo for my task management app").lower()

    # Real software build prompts that merely mention images/logos must STILL route to project generation
    project_prompts = [
        "Build a full-stack React management system with image upload",
        "Build a React dashboard app and generate a logo for it",
        "Build an e-commerce website with product images and shopping cart",
        "Create a dashboard app with charts and dark theme",
        "Create a web app that generates images using AI",
    ]
    for p in project_prompts:
        assert is_image_generation_request(p) is False, f"Project prompt misclassified as image: {p}"
        assert is_full_project_goal(p) is True, f"Project prompt lost project routing: {p}"


@pytest.mark.asyncio
async def test_orchestrator_generates_image_for_dashboard_image_prompt(db_session, tmp_path, monkeypatch):
    """End-to-end: exact user prompt generates an image artifact, NEVER a React project ZIP."""
    from app.core.config import get_settings
    from app.database.models import User

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="imgdash@example.com", full_name="Img Dash", password_hash="x", role="user")
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    conv = Conversation(user_id=user.id, title="Dashboard Image")
    db_session.add(conv)
    db_session.commit()
    db_session.refresh(conv)

    async def _fake_generate(db, *, user_id, prompt, width=768, height=768, **kwargs):
        return None, {
            "type": "image",
            "status": "ready",
            "filename": "dashboard.png",
            "mime_type": "image/png",
            "metadata": {"width": width, "height": height, "prompt": prompt},
        }

    agent = AscenAgent()
    monkeypatch.setattr(agent.images, "generate_artifact", _fake_generate)

    prompt = (
        "Generate a image modern futuristic AI technology dashboard design with a dark theme, "
        "glowing blue accents, clean cards, charts, and professional typography."
    )
    res = await agent.handle_user_request(
        db_session,
        user_id=user.id,
        conversation=conv,
        prompt=prompt,
        attached_files=[],
    )
    assert res.status == "completed"
    assert len(res.artifacts) == 1
    assert res.artifacts[0]["type"] == "image"
    assert res.artifacts[0]["metadata"]["prompt"].lower().startswith("modern futuristic ai technology dashboard")
    assert "project_bundle" not in str(res.artifacts)


def test_code_intent_classification():
    assert classify_code_intent("What is dependency injection?") == "question"
    assert classify_code_intent("Explain how useEffect works in React") == "explanation"
    assert classify_code_intent("Fix this TypeError in my Python script") == "debugging"
    assert classify_code_intent("Write a Python function to reverse a string") == "snippet"
    assert (
        classify_code_intent("Create a simple school management system using React Vite and Spring Boot.")
        == "full_project"
    )
    assert is_full_project_goal("Create a simple school management system using React Vite and Spring Boot.") is True
    assert is_full_project_goal("Build a portfolio website") is False


def test_validate_image_bytes_accepts_valid_and_rejects_fake():
    png = _make_png_bytes(size=(32, 48))
    meta_png = validate_image_bytes(png, "image/png")
    assert meta_png["mime_type"] == "image/png"
    assert meta_png["extension"] == ".png"
    assert meta_png["width"] == 32 and meta_png["height"] == 48

    jpg = _make_jpeg_bytes(size=(80, 60))
    meta_jpg = validate_image_bytes(jpg, "image/jpeg")
    assert meta_jpg["mime_type"] == "image/jpeg"
    assert meta_jpg["extension"] == ".jpg"

    # Fake HTML returned with HTTP 200 and image/png header MUST fail validation
    with pytest.raises(ValidationError):
        validate_image_bytes(b"<html><body>Not an image</body></html>", "image/png")

    # Empty bytes MUST fail validation
    with pytest.raises(ValidationError):
        validate_image_bytes(b"", "image/png")


def test_detect_tool_call_json():
    raw = """{
      "action": "dalle.text2im",
      "action_input": "{ \\"prompt\\": \\"a bouquet of colorful flowers\\" }",
      "thought": "I will generate an image of flowers."
    }"""
    parsed = detect_tool_call_json(raw)
    assert parsed is not None
    assert parsed["action"] == "dalle.text2im"
    assert parsed["input"]["prompt"] == "a bouquet of colorful flowers"

    assert detect_tool_call_json("Hello! Here are three flower facts.") is None


@pytest.mark.asyncio
async def test_consecutive_image_generation_returns_distinct_validated_artifacts(
    client, db_session, restore_providers
):
    headers, _ = register_and_login(client, email="imgqa@example.com")
    img_prov = SequentialImageProvider("pollinations", configured=True)
    restore_providers.register(img_prov)
    restore_providers.register(MockAIProvider("aihorde", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))

    # Create conversation
    conv_resp = client.post("/api/v1/conversations", json={"title": "Image QA"}, headers=headers)
    assert conv_resp.status_code == 201
    conv_id = conv_resp.json()["id"]

    # Send 3 consecutive natural-language image prompts (including adjectives & ordinals!)
    prompts = [
        "Generate an image of colorful flowers.",
        "Generate another image of a beautiful mountain landscape.",
        "Generate a third image of a modern city.",
    ]
    file_ids = []
    for p in prompts:
        r = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            json={"content": p, "mode": "auto"},
            headers=headers,
        )
        assert r.status_code == 200, r.text
        msg = r.json()["assistant_message"]
        assert msg["status"] == "completed"
        assert "dalle.text2im" not in (msg["content"] or "")
        assert "action_input" not in (msg["content"] or "")
        assert len(msg["artifacts"]) == 1
        art = msg["artifacts"][0]
        assert art["type"] == "image"
        assert art["status"] == "completed"
        assert art["file_id"]
        assert art["filename"].endswith(".png")
        assert art["preview_url"].startswith("/api/v1/files/")
        assert art["download_url"].startswith("/api/v1/files/")
        assert art["metadata"]["width"] == 64
        assert art["metadata"]["height"] == 64
        file_ids.append(art["file_id"])

        # Verify actual file download serves real PNG bytes
        dl = client.get(f"{art['download_url']}?download=1", headers=headers)
        assert dl.status_code == 200
        assert dl.content.startswith(b"\x89PNG\r\n\x1a\n")
        assert "attachment" in dl.headers.get("content-disposition", "").lower()

    # All 3 generated images MUST be distinct files (never reusing previous file_id!)
    assert len(set(file_ids)) == 3
    assert len(img_prov.calls) == 3


@pytest.mark.asyncio
async def test_hallucinated_tool_call_json_is_intercepted_and_executed(
    db_session, restore_providers, tmp_path, monkeypatch
):
    from app.core.config import get_settings
    from app.database.models import User

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="intercept@example.com", full_name="Intercept", password_hash="x")
    db_session.add(user)
    db_session.commit()
    conv = Conversation(user_id=user.id, title="Test")
    db_session.add(conv)
    db_session.commit()

    llm_mock = MockAIProvider(
        "openrouter",
        configured=True,
        reply_text='{"action": "dalle.text2im", "action_input": "{\\"prompt\\": \\"red roses in vase\\"}", "thought": "generating"}',
    )
    img_mock = SequentialImageProvider("pollinations", configured=True)
    restore_providers.register(llm_mock)
    restore_providers.register(img_mock)
    restore_providers.register(MockAIProvider("gemini", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    router = OmniRouter(registry=restore_providers)
    agent = AscenAgent(router=router, images=ImageService(router=router))
    res = await agent.handle_user_request(
        db_session,
        user_id=user.id,
        conversation=conv,
        prompt="Can you somehow visualize red roses?",
        attached_files=[],
        mode="auto",
    )
    assert res.status == "completed"
    assert "dalle.text2im" not in res.content
    assert "action_input" not in res.content
    assert len(res.artifacts) == 1
    assert res.artifacts[0]["type"] == "image"
    assert len(img_mock.calls) == 1
    assert "red roses" in img_mock.calls[0]["prompt"].lower()


@pytest.mark.asyncio
async def test_image_provider_invalid_bytes_fails_honestly(db_session, restore_providers, tmp_path, monkeypatch):
    from app.core.config import get_settings
    from app.database.models import User

    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))
    user = User(email="badimg@example.com", full_name="BadImg", password_hash="x")
    db_session.add(user)
    db_session.commit()

    bad_prov = SequentialImageProvider("pollinations", configured=True, raw_bytes=b"NOT_AN_IMAGE_HTML")
    restore_providers.register(bad_prov)
    restore_providers.register(MockAIProvider("aihorde", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))

    svc = ImageService(router=OmniRouter(registry=restore_providers))
    with pytest.raises(ProviderError):
        await svc.generate_artifact(db_session, user_id=user.id, prompt="flowers")


def test_project_builder_path_security_and_verification():
    # Path traversal and executables MUST be blocked
    with pytest.raises(ValidationError):
        sanitize_relative_project_path("../secret.txt")
    with pytest.raises(ValidationError):
        sanitize_relative_project_path("backend/run.sh")
    with pytest.raises(ValidationError):
        sanitize_relative_project_path("C:/Windows/System32/bad.java")

    stack = detect_project_stack("Create a simple school management system using React Vite and Spring Boot.")
    assert stack["slug"] == "school-management-system"
    assert stack["is_spring_react"] is True

    sample_files = {
        "frontend/package.json": '{"name":"school-ui","dependencies":{"react":"^18.3.1","react-dom":"^18.3.1"},"devDependencies":{"vite":"^5.4.0","@vitejs/plugin-react":"^4.3.1"},"scripts":{"dev":"vite","build":"vite build"}}',
        "frontend/vite.config.js": "import { defineConfig } from 'vite'; export default defineConfig({});",
        "frontend/index.html": '<!DOCTYPE html><html><body><div id="root"></div><script type="module" src="/src/main.jsx"></script></body></html>',
        "frontend/src/main.jsx": "import React from 'react'; import App from './App';",
        "frontend/src/App.jsx": "import StudentsPage from './pages/StudentsPage'; export default StudentsPage;",
        "frontend/src/pages/StudentsPage.jsx": "import { getStudents } from '../services/studentApi'; export default function StudentsPage(){return null;}",
        "frontend/src/services/studentApi.js": "export const getStudents = () => fetch('/api/students');",
        "frontend/src/components/StudentForm.jsx": "export default function StudentForm(){return null;}",
        "backend/pom.xml": "<project><dependencies><dependency><artifactId>spring-boot-starter-web</artifactId></dependency><dependency><artifactId>spring-boot-starter-data-jpa</artifactId></dependency></dependencies></project>",
        "backend/src/main/resources/application.properties": "server.port=8080\n",
        "backend/src/main/java/com/example/school/SchoolApplication.java": "package com.example.school; public class SchoolApplication {}",
        "backend/src/main/java/com/example/school/entity/Student.java": "package com.example.school.entity; public class Student {}",
        "backend/src/main/java/com/example/school/repository/StudentRepository.java": "package com.example.school.repository; public interface StudentRepository {}",
        "backend/src/main/java/com/example/school/service/StudentService.java": "package com.example.school.service; public class StudentService {}",
        "backend/src/main/java/com/example/school/controller/StudentController.java": '@RestController @RequestMapping("/api/students") public class StudentController { @GetMapping void a(){} @PostMapping void b(){} @PutMapping("/{id}") void c(){} @DeleteMapping("/{id}") void d(){} }',
        "backend/src/main/java/com/example/school/config/CorsConfig.java": "public class CorsConfig { public void addCorsMappings() {} }",
        "README.md": "# School Management System\n",
    }
    report = verify_project_files(sample_files, stack)
    assert report["passed"] is True, report["issues"]

    # CDN React import MUST fail verification!
    bad_files = dict(sample_files)
    bad_files["frontend/index.html"] = '<script src="https://unpkg.com/react@18/umd/react.production.min.js"></script>'
    bad_report = verify_project_files(bad_files, stack)
    assert bad_report["passed"] is False
    assert any(c["name"] == "no_cdn_react_imports" and not c["passed"] for c in bad_report["checks"])


def test_parse_multi_file_output():
    raw = """
=== FILE: school-management-system/frontend/src/App.jsx ===
```jsx
import StudentsPage from './pages/StudentsPage';
export default function App() { return <StudentsPage />; }
```
=== FILE: school-management-system/README.md ===
```markdown
# School Management System

## Project Structure
```text
school-management-system/
  backend/
  frontend/
```

## Run
`cd frontend && npm run dev`
```
"""
    files = parse_multi_file_output(raw, strip_root_prefix="school-management-system")
    assert "frontend/src/App.jsx" in files
    assert "README.md" in files
    assert "## Run" in files["README.md"]
    assert "school-management-system/" in files["README.md"]


@pytest.mark.asyncio
async def test_autonomous_school_project_generation_saves_verified_zip(
    client, db_session, restore_providers, monkeypatch
):
    from app.integrations.base import ProviderChatResponse
    from app.sandbox.universal_verifier import universal_verifier
    from tests.test_universal_verifier import MockDockerRunner

    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))

    class ProjectMockProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            prompt_txt = messages[-1].content
            self.calls.append({"model_id": model_id, "preview": prompt_txt[:80]})
            if "technical architecture plan" in prompt_txt.lower():
                content = "Entity Student(id, name, email, grade). CRUD /api/students."
            elif "spring boot 3" in prompt_txt.lower():
                content = """
=== FILE: backend/pom.xml ===
```xml
<project><dependencies><dependency><artifactId>spring-boot-starter-web</artifactId></dependency><dependency><artifactId>spring-boot-starter-data-jpa</artifactId></dependency></dependencies></project>
```
=== FILE: backend/src/main/resources/application.properties ===
```properties
server.port=8080
spring.datasource.url=jdbc:h2:mem:schooldb
```
=== FILE: backend/src/main/java/com/example/school/SchoolApplication.java ===
```java
package com.example.school;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
@SpringBootApplication
public class SchoolApplication {
  public static void main(String[] args) { SpringApplication.run(SchoolApplication.class, args); }
}
```
=== FILE: backend/src/main/java/com/example/school/entity/Student.java ===
```java
package com.example.school.entity;
import jakarta.persistence.Entity;
import jakarta.persistence.GeneratedValue;
import jakarta.persistence.Id;
@Entity
public class Student {
  @Id @GeneratedValue private Long id;
  private String name;
  private String email;
  private String grade;
  public Long getId() { return id; }
  public void setId(Long id) { this.id = id; }
  public String getName() { return name; }
  public void setName(String name) { this.name = name; }
  public String getEmail() { return email; }
  public void setEmail(String email) { this.email = email; }
  public String getGrade() { return grade; }
  public void setGrade(String grade) { this.grade = grade; }
}
```
=== FILE: backend/src/main/java/com/example/school/repository/StudentRepository.java ===
```java
package com.example.school.repository;
import com.example.school.entity.Student;
import org.springframework.data.jpa.repository.JpaRepository;
public interface StudentRepository extends JpaRepository<Student, Long> {}
```
=== FILE: backend/src/main/java/com/example/school/service/StudentService.java ===
```java
package com.example.school.service;
import com.example.school.entity.Student;
import com.example.school.repository.StudentRepository;
import java.util.List;
import org.springframework.stereotype.Service;
@Service
public class StudentService {
  private final StudentRepository studentRepository;
  public StudentService(StudentRepository studentRepository) { this.studentRepository = studentRepository; }
  public List<Student> listAll() { return studentRepository.findAll(); }
  public Student getById(Long id) { return studentRepository.findById(id).orElseThrow(); }
  public Student create(Student student) { return studentRepository.save(student); }
  public Student update(Long id, Student updated) {
    Student existing = studentRepository.findById(id).orElseThrow();
    existing.setName(updated.getName());
    existing.setEmail(updated.getEmail());
    existing.setGrade(updated.getGrade());
    return studentRepository.save(existing);
  }
  public void delete(Long id) { studentRepository.deleteById(id); }
}
```
=== FILE: backend/src/main/java/com/example/school/controller/StudentController.java ===
```java
package com.example.school.controller;
import com.example.school.entity.Student;
import com.example.school.service.StudentService;
import java.util.List;
import org.springframework.web.bind.annotation.*;
@RestController @RequestMapping("/api/students")
public class StudentController {
  private final StudentService service;
  public StudentController(StudentService service) { this.service = service; }
  @GetMapping public List<Student> list() { return service.listAll(); }
  @GetMapping("/{id}") public Student get(@PathVariable Long id) { return service.getById(id); }
  @PostMapping public Student create(@RequestBody Student student) { return service.create(student); }
  @PutMapping("/{id}") public Student update(@PathVariable Long id, @RequestBody Student student) { return service.update(id, student); }
  @DeleteMapping("/{id}") public void delete(@PathVariable Long id) { service.delete(id); }
}
```
=== FILE: backend/src/main/java/com/example/school/config/CorsConfig.java ===
```java
package com.example.school.config;
import org.springframework.context.annotation.Configuration;
import org.springframework.web.servlet.config.annotation.CorsRegistry;
import org.springframework.web.servlet.config.annotation.WebMvcConfigurer;
@Configuration
public class CorsConfig implements WebMvcConfigurer {
  @Override
  public void addCorsMappings(CorsRegistry registry) {
    registry.addMapping("/api/**").allowedOrigins("http://localhost:5173").allowedMethods("GET","POST","PUT","DELETE");
  }
}
```
"""
            elif "react-vite" in prompt_txt.lower():
                content = """
=== FILE: frontend/package.json ===
```json
{"name":"school-frontend","dependencies":{"react":"^18.3.1","react-dom":"^18.3.1"},"devDependencies":{"vite":"^5.4.0","@vitejs/plugin-react":"^4.3.1"},"scripts":{"dev":"vite","build":"vite build"}}
```
=== FILE: frontend/vite.config.js ===
```js
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
export default defineConfig({ plugins: [react()] });
```
=== FILE: frontend/index.html ===
```html
<!DOCTYPE html><html><head><title>School</title></head><body><div id="root"></div><script type="module" src="/src/main.jsx"></script></body></html>
```
=== FILE: frontend/src/main.jsx ===
```jsx
import React from 'react';
import App from './App';
export default App;
```
=== FILE: frontend/src/App.jsx ===
```jsx
import SchoolPage from './pages/SchoolPage';
export default SchoolPage;
```
=== FILE: frontend/src/services/studentApi.js ===
```js
export const listStudents = () => fetch('/api/students').then((r) => r.json());
export const createStudent = (data) => fetch('/api/students', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }).then((r) => r.json());
export const updateStudent = (id, data) => fetch(`/api/students/${id}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }).then((r) => r.json());
export const deleteStudent = (id) => fetch(`/api/students/${id}`, { method: 'DELETE' });
```
=== FILE: frontend/src/components/StudentForm.jsx ===
```jsx
import React from 'react';
export default function StudentForm({ name, onChangeName, isEditing = false }) {
  return (
    <>
      <input value={name} onChange={(e) => onChangeName(e.target.value)} placeholder="Student name" />
      <button type="submit">{isEditing ? 'Update Student' : 'Add Student'}</button>
    </>
  );
}
```
=== FILE: frontend/src/pages/SchoolPage.jsx ===
```jsx
import React, { useEffect, useState } from 'react';
import StudentForm from '../components/StudentForm';
import { listStudents, createStudent, updateStudent, deleteStudent } from '../services/studentApi';
export default function SchoolPage() {
  const [students, setStudents] = useState([]);
  const [name, setName] = useState('');
  const [editing, setEditing] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const load = async () => {
    try { setLoading(true); setError(''); setStudents(await listStudents()); }
    catch (e) { setError('Failed to load students'); }
    finally { setLoading(false); }
  };
  useEffect(() => { load(); }, []);
  const handleSubmit = async (e) => {
    e.preventDefault();
    if (editing) { await updateStudent(editing.id, { name }); setEditing(null); }
    else { await createStudent({ name }); }
    setName('');
    await load();
  };
  const handleDelete = async (id) => { await deleteStudent(id); await load(); };
  if (loading) return <p>Loading...</p>;
  if (error) return <p role="alert">{error}</p>;
  return (
    <div>
      <form onSubmit={handleSubmit}>
        <StudentForm name={name} onChangeName={setName} isEditing={Boolean(editing)} />
      </form>
      {students.length === 0 ? <p>No students found.</p> : (
        <ul>{students.map((s) => (
          <li key={s.id}>{s.name}
            <button onClick={() => { setEditing(s); setName(s.name); }}>Edit</button>
            <button onClick={() => handleDelete(s.id)}>Delete</button>
          </li>
        ))}</ul>
      )}
    </div>
  );
}
```
"""
            else:
                content = "=== FILE: README.md ===\n```markdown\n# School Management System\n```"
            return ProviderChatResponse(content=content, provider=self.name, model_id=model_id, latency_ms=10)

    mock = ProjectMockProvider("gemini", configured=True)
    restore_providers.register(mock)
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    headers, _ = register_and_login(client, email="projqa@example.com")
    conv = client.post("/api/v1/conversations", json={"title": "Project QA"}, headers=headers).json()
    res = client.post(
        f"/api/v1/conversations/{conv['id']}/messages",
        json={"content": "Create a simple school management system using React Vite and Spring Boot."},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    msg = res.json()["assistant_message"]
    assert msg["status"] == "completed_unverified", msg
    assert len(msg["artifacts"]) == 1
    bundle = msg["artifacts"][0]
    assert bundle["type"] == "project_bundle"
    assert bundle["filename"] == "school-management-system.zip"
    assert bundle["file_count"] >= 16
    assert bundle["verification"]["passed"] is True
    assert bundle["verification"]["verification_status"] == "UNCOMPILED"
    assert bundle["verification"]["fully_verified"] is False

    # Download ZIP and verify real contents inside!
    dl = client.get(f"{bundle['download_url']}?download=1", headers=headers)
    assert dl.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(dl.content))
    names = zf.namelist()
    assert "school-management-system/backend/pom.xml" in names
    assert "school-management-system/frontend/package.json" in names
    assert "school-management-system/README.md" in names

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
    client, db_session, restore_providers
):
    from app.integrations.base import ProviderChatResponse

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
public class SchoolApplication {}
```
=== FILE: backend/src/main/java/com/example/school/entity/Student.java ===
```java
package com.example.school.entity;
public class Student {}
```
=== FILE: backend/src/main/java/com/example/school/repository/StudentRepository.java ===
```java
package com.example.school.repository;
public interface StudentRepository {}
```
=== FILE: backend/src/main/java/com/example/school/service/StudentService.java ===
```java
package com.example.school.service;
public class StudentService {}
```
=== FILE: backend/src/main/java/com/example/school/controller/StudentController.java ===
```java
package com.example.school.controller;
@RestController @RequestMapping("/api/students")
public class StudentController {
  @GetMapping public void list() {}
  @GetMapping("/{id}") public void get() {}
  @PostMapping public void create() {}
  @PutMapping("/{id}") public void update() {}
  @DeleteMapping("/{id}") public void delete() {}
}
```
=== FILE: backend/src/main/java/com/example/school/config/CorsConfig.java ===
```java
package com.example.school.config;
public class CorsConfig { public void addCorsMappings() {} }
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
import StudentsPage from './pages/StudentsPage';
export default StudentsPage;
```
=== FILE: frontend/src/services/studentApi.js ===
```js
export const listStudents = () => fetch('/api/students');
```
=== FILE: frontend/src/components/StudentForm.jsx ===
```jsx
export default function StudentForm() { return null; }
```
=== FILE: frontend/src/pages/StudentsPage.jsx ===
```jsx
import StudentForm from '../components/StudentForm';
import { listStudents } from '../services/studentApi';
export default function StudentsPage() { listStudents(); return StudentForm(); }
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
    assert msg["status"] == "completed", msg
    assert len(msg["artifacts"]) == 1
    bundle = msg["artifacts"][0]
    assert bundle["type"] == "project_bundle"
    assert bundle["filename"] == "school-management-system.zip"
    assert bundle["file_count"] >= 16
    assert bundle["verification"]["passed"] is True

    # Download ZIP and verify real contents inside!
    dl = client.get(f"{bundle['download_url']}?download=1", headers=headers)
    assert dl.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(dl.content))
    names = zf.namelist()
    assert "school-management-system/backend/pom.xml" in names
    assert "school-management-system/frontend/package.json" in names
    assert "school-management-system/README.md" in names

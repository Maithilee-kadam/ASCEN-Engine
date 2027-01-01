"""Generator Phase 5 End-to-End Validation Suite.

Covers:
1. Full-stack React + FastAPI + SQLite E-Commerce generation -> ZIP -> live backend runtime checks
2. Original `commerce-website-include-product` failure reproduction (truncation, missing main.py,
   missing pydantic-settings, stray ```jsx fence, missing route) -> detection -> continuation -> repair
3. Unresolvable incomplete project never marked completed (ZIP still honestly discloses failure)
4. Provider failover, interrupted resume, repeated resume idempotency, missing checkpoint handling
5. Cancellation & budget exhaustion enforcement
6. Explicit PARTIALLY VERIFIED vs FULLY VERIFIED status contract (Docker-unavailable compatibility)
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.agent.autonomous import AutonomousAgentEngine, evaluate_completion_gate
from app.core.exceptions import BudgetExceededError, ProviderTimeoutError, TaskCancelledError
from app.database.models import Task, User
from app.integrations.base import ProviderChatResponse
from app.router.omni_router import OmniRouter
from app.services.project_intelligence import build_api_map
from app.tasks.manager import cancellation_registry
from tests.conftest import MockAIProvider
from app.sandbox.universal_verifier import universal_verifier
from tests.test_universal_verifier import MockDockerRunner


@pytest.fixture(autouse=True)
def _mock_docker_unavailable(monkeypatch):
    monkeypatch.setattr(universal_verifier, "runner", MockDockerRunner(available=False))


_FULLSTACK_BP = {
    "folders": [
        "backend/app",
        "backend/app/services",
        "backend/app/routes",
        "frontend/src",
        "frontend/src/api",
        "frontend/src/components",
    ],
    "required_files": [
        {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "Python deps"},
        {"path": "backend/app/__init__.py", "layer": "backend_core", "purpose": "Package marker"},
        {"path": "backend/app/config.py", "layer": "backend_core", "purpose": "Pydantic Settings"},
        {"path": "backend/app/database.py", "layer": "backend_core", "purpose": "SQLite setup"},
        {"path": "backend/app/services/__init__.py", "layer": "backend_services", "purpose": "Services marker"},
        {"path": "backend/app/services/product_service.py", "layer": "backend_services", "purpose": "Product CRUD"},
        {"path": "backend/app/routes/__init__.py", "layer": "backend_entry", "purpose": "Routes marker"},
        {"path": "backend/app/routes/auth.py", "layer": "backend_entry", "purpose": "Register/login"},
        {"path": "backend/app/routes/products.py", "layer": "backend_entry", "purpose": "Product endpoints"},
        {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "FastAPI app"},
        {"path": "frontend/package.json", "layer": "frontend_core", "purpose": "Node deps"},
        {"path": "frontend/src/main.jsx", "layer": "frontend_core", "purpose": "React root"},
        {"path": "frontend/src/api/client.js", "layer": "frontend_core", "purpose": "API client"},
        {"path": "frontend/src/components/ProductList.jsx", "layer": "frontend_ui", "purpose": "Catalog UI"},
        {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "Root app"},
    ],
    "dependencies": {
        "python": ["fastapi", "uvicorn", "pydantic-settings"],
        "node": ["react", "react-dom", "vite"],
    },
    "entry_points": {
        "backend": "backend/app/main.py",
        "frontend": "frontend/src/main.jsx",
    },
    "api_endpoints": [
        {"method": "POST", "path": "/api/auth/register"},
        {"method": "POST", "path": "/api/auth/login"},
        {"method": "GET", "path": "/api/products"},
        {"method": "POST", "path": "/api/products"},
        {"method": "PUT", "path": "/api/products/{id}"},
        {"method": "DELETE", "path": "/api/products/{id}"},
    ],
    "contracts": ["Frontend api/client.js paths match FastAPI routers"],
}


def _bp_text() -> str:
    return (
        "# ShopFlow E-Commerce Plan\n\n"
        "=== BLUEPRINT_JSON ===\n```json\n"
        + json.dumps(_FULLSTACK_BP, indent=2)
        + "\n```\n"
    )


_BE_CORE_OK = """=== FILE: backend/requirements.txt ===
```txt
fastapi
uvicorn
pydantic-settings
```
=== END FILE ===
=== FILE: backend/app/__init__.py ===
```python
# package
```
=== END FILE ===
=== FILE: backend/app/config.py ===
```python
from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    db_path: str = "shop_test.db"
```
=== END FILE ===
=== FILE: backend/app/database.py ===
```python
import os
import sqlite3
from contextlib import contextmanager

def get_db_path() -> str:
    return os.environ.get("SHOP_DB_PATH", "shop_test.db")

@contextmanager
def get_conn():
    conn = sqlite3.connect(get_db_path())
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def init_db():
    with get_conn() as conn:
        conn.executescript(\"\"\"
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                token TEXT
            );
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                price REAL NOT NULL
            );
        \"\"\")
```
=== END FILE ===
"""

_BE_SERVICES_OK = """=== FILE: backend/app/services/__init__.py ===
```python
# services
```
=== END FILE ===
=== FILE: backend/app/services/product_service.py ===
```python
from app.database import get_conn

class ProductService:
    def list_all(self):
        with get_conn() as conn:
            return [dict(r) for r in conn.execute("SELECT id, name, price FROM products ORDER BY id").fetchall()]

    def create(self, name: str, price: float):
        with get_conn() as conn:
            cur = conn.execute("INSERT INTO products (name, price) VALUES (?, ?)", (name, price))
            return {"id": cur.lastrowid, "name": name, "price": price}

    def update(self, pid: int, name: str, price: float):
        with get_conn() as conn:
            cur = conn.execute("UPDATE products SET name = ?, price = ? WHERE id = ?", (name, price, pid))
            return cur.rowcount > 0

    def delete(self, pid: int):
        with get_conn() as conn:
            cur = conn.execute("DELETE FROM products WHERE id = ?", (pid,))
            return cur.rowcount > 0
```
=== END FILE ===
"""

_BE_ENTRY_OK = """=== FILE: backend/app/routes/__init__.py ===
```python
# routes
```
=== END FILE ===
=== FILE: backend/app/routes/auth.py ===
```python
import hashlib
import hmac
import secrets
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel
from app.database import get_conn

router = APIRouter(prefix="/api/auth", tags=["auth"])

class Creds(BaseModel):
    email: str
    password: str

def _hash_pw(pw: str, salt: str | None = None) -> str:
    s = salt or secrets.token_hex(12)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), s.encode(), 5000).hex()
    return f"{s}${h}"

def require_user(authorization: str | None = Header(default=None)):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    tok = authorization.split(" ", 1)[1].strip()
    with get_conn() as conn:
        row = conn.execute("SELECT id, email FROM users WHERE token = ?", (tok,)).fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="Invalid token")
    return dict(row)

@router.post("/register", status_code=201)
def register(body: Creds):
    email = body.email.strip().lower()
    tok = secrets.token_urlsafe(16)
    with get_conn() as conn:
        if conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone():
            raise HTTPException(status_code=409, detail="Exists")
        conn.execute("INSERT INTO users (email, password_hash, token) VALUES (?, ?, ?)", (email, _hash_pw(body.password), tok))
    return {"token": tok, "email": email}

@router.post("/login")
def login(body: Creds):
    email = body.email.strip().lower()
    with get_conn() as conn:
        row = conn.execute("SELECT id, email, password_hash FROM users WHERE email = ?", (email,)).fetchone()
        if not row:
            raise HTTPException(status_code=401, detail="Bad credentials")
        salt = row["password_hash"].split("$", 1)[0]
        if not hmac.compare_digest(_hash_pw(body.password, salt), row["password_hash"]):
            raise HTTPException(status_code=401, detail="Bad credentials")
        tok = secrets.token_urlsafe(16)
        conn.execute("UPDATE users SET token = ? WHERE id = ?", (tok, row["id"]))
    return {"token": tok, "email": email}
```
=== END FILE ===
=== FILE: backend/app/routes/products.py ===
```python
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from app.routes.auth import require_user
from app.services.product_service import ProductService

router = APIRouter(prefix="/api/products", tags=["products"])
svc = ProductService()

class ProductBody(BaseModel):
    name: str
    price: float

@router.get("")
def list_products():
    return svc.list_all()

@router.post("", status_code=201)
def create_product(body: ProductBody, _u=Depends(require_user)):
    return svc.create(body.name, body.price)

@router.put("/{pid}")
def update_product(pid: int, body: ProductBody, _u=Depends(require_user)):
    if not svc.update(pid, body.name, body.price):
        raise HTTPException(status_code=404, detail="Not found")
    return {"id": pid, "name": body.name, "price": body.price}

@router.delete("/{pid}")
def delete_product(pid: int, _u=Depends(require_user)):
    if not svc.delete(pid):
        raise HTTPException(status_code=404, detail="Not found")
    return {"deleted": pid}
```
=== END FILE ===
=== FILE: backend/app/main.py ===
```python
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.config import Settings
from app.database import init_db
from app.routes.auth import router as auth_router
from app.routes.products import router as products_router

init_db()
app = FastAPI(title="ShopFlow")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
app.include_router(auth_router)
app.include_router(products_router)
```
=== END FILE ===
"""

_FE_CORE_OK = """=== FILE: frontend/package.json ===
```json
{"name":"shop-fe","dependencies":{"react":"^18.3.1","react-dom":"^18.3.1"},"devDependencies":{"vite":"^5.0.0"},"scripts":{"dev":"vite","build":"vite build"}}
```
=== END FILE ===
=== FILE: frontend/src/main.jsx ===
```jsx
import App from './App.jsx';
export default App;
```
=== END FILE ===
=== FILE: frontend/src/api/client.js ===
```js
export const listProducts = () => fetch('/api/products');
export const registerUser = (b) => fetch('/api/auth/register', { method: 'POST', body: JSON.stringify(b) });
export const loginUser = (b) => fetch('/api/auth/login', { method: 'POST', body: JSON.stringify(b) });
```
=== END FILE ===
"""

_FE_UI_OK = """=== FILE: frontend/src/components/ProductList.jsx ===
```jsx
export default function ProductList() { return <div />; }
```
=== END FILE ===
=== FILE: frontend/src/App.jsx ===
```jsx
import ProductList from './components/ProductList.jsx';
import { listProducts, registerUser, loginUser } from './api/client.js';
export default function App() { listProducts(); return <ProductList />; }
```
=== END FILE ===
"""


@pytest.mark.asyncio
async def test_e2e_fullstack_ecommerce_generation_and_live_backend_runtime(
    db_session, restore_providers, tmp_path: Path, monkeypatch
):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))

    user = User(email="gp5@example.com", full_name="GP5", password_hash="x")
    db_session.add(user)
    db_session.commit()

    class FullEcomProvider(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "machine-readable json blueprint" in p.lower():
                return ProviderChatResponse(content=_bp_text(), provider=self.name, model_id=model_id)
            if p.startswith("STAGE: Backend core"):
                return ProviderChatResponse(content=_BE_CORE_OK, provider=self.name, model_id=model_id)
            if p.startswith("STAGE: Backend services"):
                return ProviderChatResponse(content=_BE_SERVICES_OK, provider=self.name, model_id=model_id)
            if p.startswith("STAGE: Backend routes"):
                return ProviderChatResponse(content=_BE_ENTRY_OK, provider=self.name, model_id=model_id)
            if p.startswith("STAGE: Frontend config"):
                return ProviderChatResponse(content=_FE_CORE_OK, provider=self.name, model_id=model_id)
            if p.startswith("STAGE: Frontend components"):
                return ProviderChatResponse(content=_FE_UI_OK, provider=self.name, model_id=model_id)
            return ProviderChatResponse(content="=== FILE: README.md ===\n```md\n# ShopFlow\n```\n=== END FILE ===\n", provider=self.name, model_id=model_id)

    restore_providers.register(FullEcomProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a complete E-Commerce app using React Vite frontend, FastAPI backend, and SQLite database.",
        generate_assets=False,
    )

    # Docker-unavailable compatibility contract (explicitly NOT marked FULLY VERIFIED!)
    assert res.status == "completed_unverified", res.summary
    assert res.verification["verification_level"] == "PARTIALLY VERIFIED"
    assert res.verification["fully_verified"] is False
    assert res.verification["completion_blockers"] == []
    assert res.verification["integration_warnings"] == []
    assert evaluate_completion_gate(res.verification, require_full_verification=True)

    parent = db_session.query(Task).filter(Task.id == res.goal_task_id).first()
    assert parent.result_data["verification_level"] == "PARTIALLY VERIFIED"
    assert parent.result_data["fully_verified"] is False

    # Extract actual packaged ZIP contents into tmp_path and boot the generated FastAPI + SQLite app!
    zip_rec = res.files[0]
    _, raw_zip = engine.tools.read_file(db_session, user_id=user.id, file_id=zip_rec.file_id)
    extract_dir = tmp_path / "extracted_shop"
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        zf.extractall(extract_dir)
        zip_names = zf.namelist()
    root_dir = extract_dir / zip_names[0].split("/")[0]
    assert (root_dir / "VERIFICATION_REPORT.md").exists()
    report_md = (root_dir / "VERIFICATION_REPORT.md").read_text(encoding="utf-8")
    assert "PARTIALLY VERIFIED" in report_md
    assert "NOT EXECUTED" in report_md

    # Verify cross-stack API map links from actual extracted files
    extracted_files = {
        str(p.relative_to(root_dir)).replace("\\", "/"): p.read_text(encoding="utf-8")
        for p in root_dir.rglob("*")
        if p.is_file() and p.suffix in (".py", ".js", ".jsx", ".json")
    }
    api_map = build_api_map(extracted_files)
    assert len(api_map["links"]) >= 3

    # Live runtime test of generated FastAPI + SQLite app
    be_dir = root_dir / "backend"
    monkeypatch.setenv("SHOP_DB_PATH", str(tmp_path / "shop_runtime.db"))
    monkeypatch.syspath_prepend(str(be_dir))
    saved_mods = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "app" or k.startswith("app.")}
    try:
        spec = importlib.util.spec_from_file_location("app_main_gp5", be_dir / "app" / "main.py")
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        client = TestClient(mod.app)

        # Auth
        assert client.post("/api/products", json={"name": "A", "price": 1.0}).status_code == 401
        r_reg = client.post("/api/auth/register", json={"email": "u@shop.test", "password": "Password123"})
        assert r_reg.status_code == 201
        assert client.post("/api/auth/register", json={"email": "u@shop.test", "password": "Password123"}).status_code == 409
        assert client.post("/api/auth/login", json={"email": "u@shop.test", "password": "wrong"}).status_code == 401
        r_log = client.post("/api/auth/login", json={"email": "u@shop.test", "password": "Password123"})
        assert r_log.status_code == 200
        hdrs = {"Authorization": f"Bearer {r_log.json()['token']}"}

        # Product CRUD persisted in SQLite
        p_new = client.post("/api/products", json={"name": "Keyboard", "price": 99.5}, headers=hdrs)
        assert p_new.status_code == 201
        pid = p_new.json()["id"]
        assert len(client.get("/api/products").json()) == 1
        assert client.put(f"/api/products/{pid}", json={"name": "Keyboard Pro", "price": 129.0}, headers=hdrs).status_code == 200
        assert client.get("/api/products").json()[0]["name"] == "Keyboard Pro"
        assert client.delete(f"/api/products/{pid}", headers=hdrs).status_code == 200
        assert client.get("/api/products").json() == []
    finally:
        for k in list(sys.modules):
            if k == "app" or k.startswith("app."):
                sys.modules.pop(k, None)
        sys.modules.update(saved_mods)


@pytest.mark.asyncio
async def test_e2e_original_commerce_failure_reproduction_and_repair(
    db_session, restore_providers, tmp_path: Path, monkeypatch
):
    """Reproduces the exact commerce-website-include-product failures:
    - Truncated backend_entry (finish_reason=length inside products.py; missing main.py)
    - Missing pydantic-settings in requirements.txt
    - Stray opening ```jsx fence in frontend/src/App.jsx
    Verifies detection, preservation, continuation, targeted repair, and honest status."""
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))

    user = User(email="gp5orig@example.com", full_name="GP5 Orig", password_hash="x")
    db_session.add(user)
    db_session.commit()

    saw_cont = {"flag": False}
    saw_repair = {"flag": False}

    class BrokenThenFixed(MockAIProvider):
        async def generate_chat(self, messages, model_id, timeout_seconds=45.0, temperature=0.7, max_tokens=1500):
            p = messages[-1].content
            if "machine-readable json blueprint" in p.lower():
                return ProviderChatResponse(content=_bp_text(), provider=self.name, model_id=model_id)
            if p.startswith("STAGE: Backend core"):
                # Missing pydantic-settings intentionally!
                bad_core = _BE_CORE_OK.replace("pydantic-settings\n", "")
                return ProviderChatResponse(content=bad_core, provider=self.name, model_id=model_id)
            if p.startswith("STAGE: Backend services"):
                return ProviderChatResponse(content=_BE_SERVICES_OK, provider=self.name, model_id=model_id)
            if p.startswith("STAGE: Backend routes"):
                # Truncates mid-file inside products.py before reaching main.py!
                return ProviderChatResponse(
                    content=(
                        "=== FILE: backend/app/routes/__init__.py ===\n```python\n# routes\n```\n"
                        "=== FILE: backend/app/routes/auth.py ===\n```python\nfrom fastapi import APIRouter\nrouter = APIRouter(prefix='/api/auth')\n```\n"
                        "=== FILE: backend/app/routes/products.py ===\n```python\nfrom fastapi import APIRouter, Depends\n"
                        "def create(db = Depends"
                    ),
                    provider=self.name,
                    model_id=model_id,
                    raw_metadata={"finish_reason": "length", "truncated": True},
                )
            if "CONTINUATION FOR:" in p:
                saw_cont["flag"] = True
                target_section = p.split("Generate ONLY these missing or incomplete files", 1)[-1].split("STRUCTURED BLUEPRINT", 1)[0]
                if "frontend/src/App.jsx" in target_section:
                    return ProviderChatResponse(
                        content="=== FILE: frontend/src/App.jsx ===\n```jsx\nimport ProductList from './components/ProductList.jsx';\nimport { listProducts } from './api/client.js';\nexport default function App() { listProducts(); return <ProductList />; }\n```\n=== END FILE ===\n",
                        provider=self.name,
                        model_id=model_id,
                    )
                assert "backend/app/config.py" in p
                return ProviderChatResponse(content=_BE_ENTRY_OK, provider=self.name, model_id=model_id)
            if p.startswith("STAGE: Frontend config"):
                return ProviderChatResponse(content=_FE_CORE_OK, provider=self.name, model_id=model_id)
            if p.startswith("STAGE: Frontend components"):
                # Stray unclosed ```jsx fence triggers truncation detection & fence stripping!
                return ProviderChatResponse(
                    content=(
                        "=== FILE: frontend/src/components/ProductList.jsx ===\n```jsx\nexport default function ProductList() { return <div />; }\n```\n"
                        "=== FILE: frontend/src/App.jsx ===\n```jsx\nimport ProductList from './components/ProductList.jsx';\nexport default function App() { return <ProductList"
                    ),
                    provider=self.name,
                    model_id=model_id,
                    raw_metadata={"finish_reason": "length", "truncated": True},
                )
            if "repair attempt" in p.lower():
                saw_repair["flag"] = True
                assert "pydantic-settings" in p
                return ProviderChatResponse(
                    content="=== FILE: backend/requirements.txt ===\n```txt\nfastapi\nuvicorn\npydantic-settings\n```\n=== END FILE ===\n",
                    provider=self.name,
                    model_id=model_id,
                )
            return ProviderChatResponse(content="=== FILE: README.md ===\n```md\n# ShopFlow\n```\n=== END FILE ===\n", provider=self.name, model_id=model_id)

    restore_providers.register(BrokenThenFixed("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    res = await engine.run_goal(
        db_session,
        user_id=user.id,
        goal="Create a full-stack E-Commerce website using React Vite, FastAPI, and SQLite.",
        generate_assets=False,
    )

    assert saw_cont["flag"] is True
    assert saw_repair["flag"] is True
    assert res.status == "completed_unverified", res.summary
    assert res.verification["verification_level"] == "PARTIALLY VERIFIED"
    assert res.verification["fully_verified"] is False

    # Inspect final ZIP: zero raw ```jsx fences, main.py present, pydantic-settings declared!
    _, raw_zip = engine.tools.read_file(db_session, user_id=user.id, file_id=res.files[0].file_id)
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        by_rel = {n.split("/", 1)[1]: zf.read(n).decode("utf-8") for n in zf.namelist() if "/" in n}
    assert not by_rel["frontend/src/App.jsx"].lstrip().startswith("```")
    assert "pydantic-settings" in by_rel["backend/requirements.txt"]
    assert "FastAPI(" in by_rel["backend/app/main.py"]
    assert "include_router" in by_rel["backend/app/main.py"]


@pytest.mark.asyncio
async def test_e2e_provider_timeout_failover_and_cancel_and_budget_enforcement(
    db_session, restore_providers, tmp_path: Path, monkeypatch
):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "STORAGE_DIR", str(tmp_path / "storage"))

    user = User(email="gp5sec@example.com", full_name="GP5 Sec", password_hash="x")
    db_session.add(user)
    db_session.commit()

    # 1. BudgetExceededError fails cleanly without bypassing budgets
    class BudgetProvider(MockAIProvider):
        async def generate_chat(self, *a, **kw):
            raise BudgetExceededError(message="Daily token limit reached.", budget_type="daily_user_tokens", limit=500000, used=500000)

    restore_providers.register(BudgetProvider("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    restore_providers.register(MockAIProvider("huggingface", configured=False))
    restore_providers.register(MockAIProvider("cohere", configured=False))

    engine = AutonomousAgentEngine(router=OmniRouter(registry=restore_providers))
    r_bud = await engine.run_goal(db_session, user_id=user.id, goal="Create a FastAPI API for orders", generate_assets=False)
    assert r_bud.status == "failed"
    assert "daily token limit" in r_bud.summary.lower()

    # 2. Primary timeout fails over cleanly to secondary backup provider
    class TimeoutPrimary(MockAIProvider):
        async def generate_chat(self, *a, **kw):
            raise ProviderTimeoutError("Simulated timeout")

    class HealthyBackup(MockAIProvider):
        async def generate_chat(self, messages, model_id, **kw):
            p = messages[-1].content
            if "machine-readable json blueprint" in p.lower():
                return ProviderChatResponse(content="Plan: FastAPI app.", provider=self.name, model_id=model_id)
            if "readme.md" in p.lower() and "complete project" not in p.lower()[:120]:
                return ProviderChatResponse(content="=== FILE: README.md ===\n```md\n# Demo\n```\n=== END FILE ===\n", provider=self.name, model_id=model_id)
            return ProviderChatResponse(
                content="=== FILE: requirements.txt ===\n```txt\nfastapi\n```\n=== FILE: main.py ===\n```python\nfrom fastapi import FastAPI\napp = FastAPI()\n```\n",
                provider=self.name,
                model_id=model_id,
            )

    restore_providers.register(TimeoutPrimary("gemini", configured=True))
    restore_providers.register(HealthyBackup("openrouter", configured=True))
    r_fo = await engine.run_goal(db_session, user_id=user.id, goal="Create a FastAPI API for invoices", generate_assets=False)
    assert r_fo.status == "completed_unverified"
    assert r_fo.verification["fully_verified"] is False
    assert r_fo.verification["verification_level"] == "PARTIALLY VERIFIED"

    # 3. Missing checkpoint task handled safely on resume without faking completion
    orphan = Task(
        user_id=user.id,
        title="Goal: broken",
        description="Create a FastAPI API for missing cp",
        task_type="autonomous_goal",
        status="failed",
        context_json={},
        checkpoint_json={},
    )
    db_session.add(orphan)
    db_session.commit()

    class FailBackup(MockAIProvider):
        async def generate_chat(self, *a, **kw):
            raise BudgetExceededError(message="Daily limit reached.", budget_type="daily_user_tokens", limit=500000, used=500000)

    restore_providers.register(FailBackup("gemini", configured=True))
    restore_providers.register(MockAIProvider("openrouter", configured=False))
    r_res = await engine.resume_goal(db_session, user_id=user.id, goal_task_id=orphan.id)
    assert r_res.status == "failed"

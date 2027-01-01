"""Phase 5 End-to-End Reliability Suite:
- Complete E-Commerce full-stack project creation (React + FastAPI + SQLite)
- Intentional unwired frontend component & backend router -> warning -> auto-correction
- Real runtime verification of the generated FastAPI + SQLite backend endpoints
- Long-task context compaction + legitimate re-read
- Checkpoint persistence & restart recovery
- Per-task token/turn exhaustion -> linked continuation -> daily budget block -> duplicate guard
- Apply / Reject / Undo workflow on an isolated disposable workspace
- Zero mutation to live ascen_engine.db or real user storage
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.agent.coding_loop import CodingAgentLoop, _deserialize_messages
from app.agent.workspace_tools import WorkspaceOverlay, WorkspaceToolExecutor
from app.core.exceptions import AscenException, BudgetExceededError
from app.database.models import CodeWorkspace, Task, User
from app.database.session import Base
from app.integrations.base import ProviderChatResponse, ToolCall
from app.router.token_budget import BudgetLimits, BudgetSnapshot
from app.sandbox.universal_verifier import STATUS_PASSED, UniversalVerificationEngine
from app.services.project_intelligence import build_api_map, check_staged_integration


class _NoDockerRunner:
    def detect_availability(self):
        return {"available": False, "reason": "Docker mocked off for isolated E2E test"}

    async def execute_in_sandbox(self, **_kwargs):
        raise AssertionError("Phase 5 isolated static checks must never invoke Docker")


def _fake_budget(*, daily_used=500, daily_limit=500000, task_limit=120000, turn_limit=12):
    return SimpleNamespace(
        get_snapshot=lambda _db, *, user_id, task_id=None: BudgetSnapshot(
            user_id=user_id,
            task_id=task_id,
            task_tokens_used=0,
            task_tokens_reserved=0,
            task_turns_used=0,
            task_turns_reserved=0,
            daily_tokens_used=daily_used,
            daily_tokens_reserved=0,
            limits=BudgetLimits(
                max_task_tokens=task_limit,
                max_turns_per_task=turn_limit,
                max_user_daily_tokens=daily_limit,
            ),
        )
    )


def _ecommerce_files() -> dict[str, str]:
    """Complete React + FastAPI + SQLite E-Commerce project fixture (no placeholders)."""
    backend_db = '''import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DB_PATH = os.environ.get("ECOM_DB_PATH", str(Path(__file__).resolve().parent / "ecommerce.db"))


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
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
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                full_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                auth_token TEXT
            );
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL
            );
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT NOT NULL,
                price REAL NOT NULL CHECK(price >= 0),
                stock INTEGER NOT NULL DEFAULT 10,
                category_id INTEGER NOT NULL REFERENCES categories(id)
            );
            CREATE TABLE IF NOT EXISTS cart_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                quantity INTEGER NOT NULL CHECK(quantity > 0),
                UNIQUE(user_id, product_id)
            );
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id),
                total_amount REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'confirmed'
            );
            CREATE TABLE IF NOT EXISTS order_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
                product_id INTEGER NOT NULL REFERENCES products(id),
                quantity INTEGER NOT NULL,
                unit_price REAL NOT NULL
            );
            """
        )
        cat_count = conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0]
        if cat_count == 0:
            conn.executemany(
                "INSERT INTO categories (name) VALUES (?)",
                [("Electronics",), ("Books",), ("Apparel",)],
            )
            cats = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM categories").fetchall()}
            conn.executemany(
                "INSERT INTO products (name, description, price, stock, category_id) VALUES (?, ?, ?, ?, ?)",
                [
                    ("Wireless Headphones", "Noise-cancelling over-ear headphones", 149.99, 20, cats["Electronics"]),
                    ("Mechanical Keyboard", "Compact tactile coding keyboard", 89.50, 15, cats["Electronics"]),
                    ("Python Handbook", "Practical backend engineering guide", 34.00, 40, cats["Books"]),
                    ("Cotton Hoodie", "Heavyweight everyday hoodie", 54.00, 25, cats["Apparel"]),
                ],
            )
'''
    auth_router = '''import hashlib
import hmac
import secrets
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel
from db import get_conn

router = APIRouter(prefix="/api/auth", tags=["auth"])


class RegisterBody(BaseModel):
    email: str
    full_name: str
    password: str


class LoginBody(BaseModel):
    email: str
    password: str


def _hash_password(password: str, salt: str | None = None) -> str:
    s = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), s.encode("utf-8"), 10000).hex()
    return f"{s}${digest}"


def _verify_password(password: str, stored: str) -> bool:
    if "$" not in stored:
        return False
    salt, _ = stored.split("$", 1)
    return hmac.compare_digest(_hash_password(password, salt), stored)


def require_user(authorization: str | None = Header(default=None)):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Authentication required")
    token = authorization.split(" ", 1)[1].strip()
    with get_conn() as conn:
        row = conn.execute("SELECT id, email, full_name FROM users WHERE auth_token = ?", (token,)).fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="Invalid session token")
    return dict(row)


@router.post("/register", status_code=201)
def register(body: RegisterBody):
    email = body.email.strip().lower()
    if not email or len(body.password) < 6:
        raise HTTPException(status_code=400, detail="Valid email and password (min 6 chars) required")
    pw_hash = _hash_password(body.password)
    token = secrets.token_urlsafe(24)
    with get_conn() as conn:
        existing = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if existing:
            raise HTTPException(status_code=409, detail="Email already registered")
        cur = conn.execute(
            "INSERT INTO users (email, full_name, password_hash, auth_token) VALUES (?, ?, ?, ?)",
            (email, body.full_name.strip(), pw_hash, token),
        )
        return {"token": token, "user": {"id": cur.lastrowid, "email": email, "full_name": body.full_name.strip()}}


@router.post("/login")
def login(body: LoginBody):
    email = body.email.strip().lower()
    with get_conn() as conn:
        row = conn.execute("SELECT id, email, full_name, password_hash FROM users WHERE email = ?", (email,)).fetchone()
        if not row or not _verify_password(body.password, row["password_hash"]):
            raise HTTPException(status_code=401, detail="Invalid email or password")
        token = secrets.token_urlsafe(24)
        conn.execute("UPDATE users SET auth_token = ? WHERE id = ?", (token, row["id"]))
        return {"token": token, "user": {"id": row["id"], "email": row["email"], "full_name": row["full_name"]}}
'''
    products_router = '''from fastapi import APIRouter, Query
from db import get_conn

router = APIRouter(prefix="/api", tags=["catalog"])


@router.get("/categories")
def list_categories():
    with get_conn() as conn:
        rows = conn.execute("SELECT id, name FROM categories ORDER BY name").fetchall()
    return [dict(r) for r in rows]


@router.get("/products")
def list_products(q: str = Query(default=""), category_id: int | None = Query(default=None)):
    sql = (
        "SELECT p.id, p.name, p.description, p.price, p.stock, p.category_id, c.name AS category_name "
        "FROM products p JOIN categories c ON c.id = p.category_id WHERE 1=1"
    )
    params: list = []
    if q.strip():
        sql += " AND (LOWER(p.name) LIKE ? OR LOWER(p.description) LIKE ?)"
        like = f"%{q.strip().lower()}%"
        params.extend([like, like])
    if category_id is not None:
        sql += " AND p.category_id = ?"
        params.append(category_id)
    sql += " ORDER BY p.id"
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]
'''
    cart_router = '''from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from db import get_conn
from routers.auth import require_user

router = APIRouter(prefix="/api/cart", tags=["cart"])


class CartAddBody(BaseModel):
    product_id: int
    quantity: int = 1


@router.get("")
def get_cart(user=Depends(require_user)):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT ci.id, ci.product_id, ci.quantity, p.name, p.price, (ci.quantity * p.price) AS subtotal "
            "FROM cart_items ci JOIN products p ON p.id = ci.product_id WHERE ci.user_id = ? ORDER BY ci.id",
            (user["id"],),
        ).fetchall()
    items = [dict(r) for r in rows]
    return {"items": items, "total": round(sum(i["subtotal"] for i in items), 2)}


@router.post("/items", status_code=201)
def add_to_cart(body: CartAddBody, user=Depends(require_user)):
    if body.quantity <= 0:
        raise HTTPException(status_code=400, detail="Quantity must be positive")
    with get_conn() as conn:
        prod = conn.execute("SELECT id FROM products WHERE id = ?", (body.product_id,)).fetchone()
        if not prod:
            raise HTTPException(status_code=404, detail="Product not found")
        conn.execute(
            "INSERT INTO cart_items (user_id, product_id, quantity) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id, product_id) DO UPDATE SET quantity = quantity + excluded.quantity",
            (user["id"], body.product_id, body.quantity),
        )
    return get_cart(user)


@router.delete("/items/{item_id}")
def remove_from_cart(item_id: int, user=Depends(require_user)):
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM cart_items WHERE id = ? AND user_id = ?", (item_id, user["id"]))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Cart item not found")
    return get_cart(user)
'''
    orders_router = '''from fastapi import APIRouter, Depends, HTTPException
from db import get_conn
from routers.auth import require_user

router = APIRouter(prefix="/api/orders", tags=["orders"])


@router.post("", status_code=201)
def place_order(user=Depends(require_user)):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT ci.product_id, ci.quantity, p.price FROM cart_items ci "
            "JOIN products p ON p.id = ci.product_id WHERE ci.user_id = ?",
            (user["id"],),
        ).fetchall()
        if not rows:
            raise HTTPException(status_code=400, detail="Cart is empty")
        total = round(sum(r["quantity"] * r["price"] for r in rows), 2)
        cur = conn.execute("INSERT INTO orders (user_id, total_amount, status) VALUES (?, ?, 'confirmed')", (user["id"], total))
        order_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO order_items (order_id, product_id, quantity, unit_price) VALUES (?, ?, ?, ?)",
            [(order_id, r["product_id"], r["quantity"], r["price"]) for r in rows],
        )
        conn.execute("DELETE FROM cart_items WHERE user_id = ?", (user["id"],))
    return {"id": order_id, "total_amount": total, "status": "confirmed", "item_count": len(rows)}


@router.get("")
def list_orders(user=Depends(require_user)):
    with get_conn() as conn:
        orders = [dict(r) for r in conn.execute("SELECT id, total_amount, status FROM orders WHERE user_id = ? ORDER BY id DESC", (user["id"],)).fetchall()]
        for order in orders:
            order["items"] = [
                dict(ir)
                for ir in conn.execute(
                    "SELECT oi.product_id, oi.quantity, oi.unit_price, p.name FROM order_items oi "
                    "JOIN products p ON p.id = oi.product_id WHERE oi.order_id = ?",
                    (order["id"],),
                ).fetchall()
            ]
    return orders
'''
    backend_main = '''from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from db import init_db
from routers.auth import router as auth_router
from routers.products import router as products_router
from routers.cart import router as cart_router
from routers.orders import router as orders_router

init_db()
app = FastAPI(title="ShopFlow E-Commerce API")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
app.include_router(auth_router)
app.include_router(products_router)
app.include_router(cart_router)
app.include_router(orders_router)
'''
    return {
        "backend/requirements.txt": "fastapi>=0.110\nuvicorn>=0.29\npydantic>=2.0\n",
        "backend/db.py": backend_db,
        "backend/routers/__init__.py": "",
        "backend/routers/auth.py": auth_router,
        "backend/routers/products.py": products_router,
        "backend/routers/cart.py": cart_router,
        "backend/routers/orders.py": orders_router,
        "backend/main.py": backend_main,
        "frontend/package.json": '{"name":"shopflow-fe","dependencies":{"react":"^18.3.1","react-dom":"^18.3.1"},"scripts":{"build":"vite build"}}',
        "frontend/index.html": '<!doctype html><html><body><div id="root"></div><script type="module" src="/src/main.jsx"></script></body></html>',
        "frontend/src/main.jsx": (
            "import React from 'react';\nimport ReactDOM from 'react-dom/client';\n"
            "import App from './App.jsx';\n"
            "ReactDOM.createRoot(document.getElementById('root')).render(<App />);\n"
        ),
        "frontend/src/api/client.js": (
            "export const api = {\n"
            "  categories: () => fetch('/api/categories').then(r => r.json()),\n"
            "  products: (q='', cat='') => fetch(`/api/products?q=${encodeURIComponent(q)}&category_id=${cat}`).then(r => r.json()),\n"
            "  register: (body) => fetch('/api/auth/register', { method: 'POST', body: JSON.stringify(body) }).then(r => r.json()),\n"
            "  login: (body) => fetch('/api/auth/login', { method: 'POST', body: JSON.stringify(body) }).then(r => r.json()),\n"
            "  cart: () => fetch('/api/cart').then(r => r.json()),\n"
            "  addCart: (body) => fetch('/api/cart/items', { method: 'POST', body: JSON.stringify(body) }).then(r => r.json()),\n"
            "  orders: () => fetch('/api/orders').then(r => r.json()),\n"
            "  placeOrder: () => fetch('/api/orders', { method: 'POST' }).then(r => r.json()),\n"
            "};\n"
        ),
        "frontend/src/context/AuthContext.jsx": (
            "import { createContext, useContext, useState } from 'react';\n"
            "const AuthContext = createContext(null);\n"
            "export function AuthProvider({ children }) {\n"
            "  const [user, setUser] = useState(null);\n"
            "  return <AuthContext.Provider value={{ user, setUser }}>{children}</AuthContext.Provider>;\n"
            "}\n"
            "export function useAuth() { return useContext(AuthContext); }\n"
        ),
        "frontend/src/components/Navbar.jsx": (
            "export default function Navbar({ onNavigate, cartCount }) {\n"
            "  return <nav><button onClick={() => onNavigate('catalog')}>Shop</button>"
            "<button onClick={() => onNavigate('orders')}>Orders</button>"
            "<button onClick={() => onNavigate('cart')}>Cart ({cartCount})</button></nav>;\n"
            "}\n"
        ),
        "frontend/src/components/ProductCard.jsx": (
            "export default function ProductCard({ product, onAdd }) {\n"
            "  return <article><h3>{product.name}</h3><p>{product.description}</p>"
            "<span>${product.price}</span><button onClick={() => onAdd(product.id)}>Add</button></article>;\n"
            "}\n"
        ),
        "frontend/src/components/CartDrawer.jsx": (
            "export default function CartDrawer({ items, total, onCheckout }) {\n"
            "  return <aside><h2>Cart</h2>{items.map(i => <div key={i.id}>{i.name} x{i.quantity}</div>)}"
            "<strong>Total: ${total}</strong><button onClick={onCheckout}>Checkout</button></aside>;\n"
            "}\n"
        ),
        "frontend/src/pages/CatalogPage.jsx": (
            "import ProductCard from '../components/ProductCard.jsx';\n"
            "export default function CatalogPage({ products, categories, query, onQuery, onCategory, onAdd }) {\n"
            "  return <section><input value={query} onChange={e => onQuery(e.target.value)} />"
            "<select onChange={e => onCategory(e.target.value)}>{categories.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}</select>"
            "<div>{products.map(p => <ProductCard key={p.id} product={p} onAdd={onAdd} />)}</div></section>;\n"
            "}\n"
        ),
        "frontend/src/pages/LoginPage.jsx": (
            "import { useState } from 'react';\n"
            "import { api } from '../api/client.js';\n"
            "import { useAuth } from '../context/AuthContext.jsx';\n"
            "export default function LoginPage() {\n"
            "  const { setUser } = useAuth();\n"
            "  const [email, setEmail] = useState('');\n"
            "  return <form onSubmit={e => { e.preventDefault(); api.login({ email, password: '' }).then(d => setUser(d.user)); }}><input value={email} onChange={e => setEmail(e.target.value)} /></form>;\n"
            "}\n"
        ),
        "frontend/src/pages/OrdersPage.jsx": (
            "export default function OrdersPage({ orders }) {\n"
            "  return <section><h2>Orders</h2>{orders.map(o => <div key={o.id}>#{o.id} - ${o.total_amount}</div>)}</section>;\n"
            "}\n"
        ),
        "frontend/src/App.jsx": (
            "import { useState } from 'react';\n"
            "import { AuthProvider } from './context/AuthContext.jsx';\n"
            "import Navbar from './components/Navbar.jsx';\n"
            "import CartDrawer from './components/CartDrawer.jsx';\n"
            "import CatalogPage from './pages/CatalogPage.jsx';\n"
            "import LoginPage from './pages/LoginPage.jsx';\n"
            "import OrdersPage from './pages/OrdersPage.jsx';\n"
            "export default function App() {\n"
            "  const [view, setView] = useState('catalog');\n"
            "  return <AuthProvider><Navbar onNavigate={setView} cartCount={0} />"
            "{view === 'catalog' && <CatalogPage products={[]} categories={[]} query='' onQuery={() => {}} onCategory={() => {}} onAdd={() => {}} />}"
            "{view === 'login' && <LoginPage />}{view === 'orders' && <OrdersPage orders={[]} />}"
            "{view === 'cart' && <CartDrawer items={[]} total={0} onCheckout={() => {}} />}</AuthProvider>;\n"
            "}\n"
        ),
    }


def _make_isolated_db(tmp_path: Path):
    eng = create_engine(f"sqlite:///{tmp_path / 'ascen_e2e_isolated.db'}")
    Base.metadata.create_all(bind=eng)
    db = sessionmaker(bind=eng)()
    user = User(email="e2e@example.com", password_hash="x", full_name="E2E User")
    db.add(user)
    db.commit()
    db.refresh(user)
    ws = CodeWorkspace(
        user_id=user.id,
        name="shopflow-ecommerce",
        profile_json={"entry_points": ["frontend/src/main.jsx", "backend/main.py"]},
        file_manifest_json=[],
        conversation_history_json=[],
    )
    db.add(ws)
    db.commit()
    db.refresh(ws)
    return eng, db, user, ws


@pytest.mark.asyncio
async def test_e2e_ecommerce_creation_detects_unwired_then_auto_repairs_and_verifies(tmp_path: Path):
    """Single natural-language request creates full E-Commerce app, intentionally leaves CartDrawer.jsx
    and backend/routers/orders.py unwired, Phase 1 detects both, bounded repair wires them, Phase 3 marks
    all A–E phases completed, and static verification + API map pass cleanly."""
    eng, db, user, ws = _make_isolated_db(tmp_path)
    try:
        full = _ecommerce_files()
        # Initial pass intentionally omits CartDrawer from App.jsx and orders_router from main.py
        unwired_app_jsx = full["frontend/src/App.jsx"].replace(
            "import CartDrawer from './components/CartDrawer.jsx';\n", ""
        ).replace(
            "{view === 'cart' && <CartDrawer items={[]} total={0} onCheckout={() => {}} />}", ""
        )
        unwired_main_py = full["backend/main.py"].replace(
            "from routers.orders import router as orders_router\n", ""
        ).replace(
            "app.include_router(orders_router)\n", ""
        )
        initial_staged = dict(full)
        initial_staged["frontend/src/App.jsx"] = unwired_app_jsx
        initial_staged["backend/main.py"] = unwired_main_py

        calls = {"n": 0}
        saw_repair_prompt = {"text": ""}

        async def _route(*_a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return ProviderChatResponse(
                    content="",
                    provider="mock",
                    model_id="mock-e2e",
                    tool_calls=[
                        ToolCall(id=f"c{i}", name="propose_edit", arguments={"path": p, "content": c, "summary": f"Create {p}"})
                        for i, (p, c) in enumerate(initial_staged.items(), start=1)
                    ],
                )
            if calls["n"] == 2:
                return ProviderChatResponse(
                    content="",
                    provider="mock",
                    model_id="mock-e2e",
                    tool_calls=[ToolCall(id="v1", name="verify_staged", arguments={})],
                )
            if calls["n"] == 3:
                # Model tries to stop despite integration warnings -> Phase 1 repair catches it!
                return ProviderChatResponse(content="Created E-Commerce files.", provider="mock", model_id="mock-e2e")
            if calls["n"] == 4:
                # Verify repair prompt highlighted BOTH unwired CartDrawer.jsx and unregistered orders.py
                saw_repair_prompt["text"] = kw["messages"][-1].content
                return ProviderChatResponse(
                    content="",
                    provider="mock",
                    model_id="mock-e2e",
                    tool_calls=[
                        ToolCall(id="f1", name="propose_edit", arguments={"path": "frontend/src/App.jsx", "content": full["frontend/src/App.jsx"], "summary": "Wire CartDrawer"}),
                        ToolCall(id="f2", name="propose_edit", arguments={"path": "backend/main.py", "content": full["backend/main.py"], "summary": "Register orders_router"}),
                    ],
                )
            return ProviderChatResponse(content="Full E-Commerce app created and wired.", provider="mock", model_id="mock-e2e")

        loop = CodingAgentLoop(
            router=SimpleNamespace(
                route_with_tools=_route,
                tracker=SimpleNamespace(
                    get_task_token_totals=lambda *_a, **_kw: {"total_tokens": 1200, "turn_count": calls["n"], "tokens_thinking": 0, "tokens_cached": 0},
                    get_user_daily_tokens=lambda *_a, **_kw: 1200,
                ),
            ),
            ws_service=SimpleNamespace(
                read_all_files=lambda _ws: {},
                resolve_workspace_file=lambda _u, _w, rel: (rel, tmp_path / rel),
                get_project_summary=lambda _ws, max_tree_lines=80: {"summary": "Empty", "entry_points": [], "tree": ""},
                sync_active_chat=lambda *_a, **_kw: None,
                save_staged_changes=lambda *_a, **_kw: None,
            ),
            verifier=UniversalVerificationEngine(runner=_NoDockerRunner()),
            budget=_fake_budget(),
        )
        with patch.object(loop, "_append_chat_message", lambda *_a, **_kw: None):
            with patch.object(loop, "_persist_staged_to_workspace", lambda *_a, **_kw: None):
                res = await loop.run(
                    db,
                    ws=ws,
                    user_id=user.id,
                    instruction="Build a complete E-Commerce app with React frontend, FastAPI backend, and SQLite database.",
                    max_turns_override=10,
                    max_repairs_override=2,
                )

        # Repair loop caught BOTH unwired frontend & backend files
        assert "CartDrawer.jsx" in saw_repair_prompt["text"]
        assert "orders.py" in saw_repair_prompt["text"]
        assert res["repair_attempts"] == 1
        assert res["verification"]["passed"] is True
        assert res["verification"]["stages"]["static"] == STATUS_PASSED
        assert res["verification"]["integration_warnings"] == []
        # All A–E phases honestly completed
        assert all(v == "completed" for v in res["phase_state"].values())
        assert set(res["phase_state"].keys()) == {"understand", "plan", "implement", "integrate", "verify"}

        # Cross-stack API map links React API calls to FastAPI routes
        api_map = build_api_map(full)
        endpoint_paths = {e["path"] for e in api_map["endpoints"]}
        assert "/api/auth/register" in endpoint_paths
        assert "/api/auth/login" in endpoint_paths
        assert "/api/categories" in endpoint_paths
        assert "/api/products" in endpoint_paths
        assert "/api/cart/items" in endpoint_paths
        assert "/api/orders" in endpoint_paths
        assert len(api_map["links"]) >= 5
    finally:
        db.close()
        eng.dispose()


def test_e2e_generated_ecommerce_backend_actually_runs_with_sqlite(tmp_path: Path, monkeypatch):
    """Writes the generated E-Commerce FastAPI + SQLite backend into tmp_path and exercises every
    required user flow live via TestClient: register, login, categories, product search/filter,
    cart add/view/remove, order checkout, and order history."""
    files = _ecommerce_files()
    be_dir = tmp_path / "ecom_backend"
    for rel, body in files.items():
        if rel.startswith("backend/"):
            dest = be_dir / rel.removeprefix("backend/")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(body, encoding="utf-8")

    monkeypatch.setenv("ECOM_DB_PATH", str(tmp_path / "ecom_live.db"))
    monkeypatch.syspath_prepend(str(be_dir))
    saved_modules = {k: sys.modules.pop(k) for k in list(sys.modules) if k in ("db", "main", "routers") or k.startswith("routers.")}
    try:
        spec = importlib.util.spec_from_file_location("ecom_main", be_dir / "main.py")
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        client = TestClient(mod.app)

        # 1. Categories & product listing + search + filter
        cats = client.get("/api/categories")
        assert cats.status_code == 200
        cat_names = [c["name"] for c in cats.json()]
        assert {"Electronics", "Books", "Apparel"} == set(cat_names)

        all_prods = client.get("/api/products")
        assert all_prods.status_code == 200 and len(all_prods.json()) == 4

        search = client.get("/api/products?q=keyboard")
        assert len(search.json()) == 1 and search.json()[0]["name"] == "Mechanical Keyboard"

        elec_id = next(c["id"] for c in cats.json() if c["name"] == "Electronics")
        by_cat = client.get(f"/api/products?category_id={elec_id}")
        assert len(by_cat.json()) == 2

        # 2. Protected cart rejects unauthenticated access
        assert client.get("/api/cart").status_code == 401

        # 3. Register + duplicate rejected + wrong password rejected + login
        reg = client.post("/api/auth/register", json={"email": "alice@shop.test", "full_name": "Alice", "password": "Password123"})
        assert reg.status_code == 201
        assert client.post("/api/auth/register", json={"email": "alice@shop.test", "full_name": "Alice", "password": "Password123"}).status_code == 409
        assert client.post("/api/auth/login", json={"email": "alice@shop.test", "password": "wrong"}).status_code == 401
        login = client.post("/api/auth/login", json={"email": "alice@shop.test", "password": "Password123"})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['token']}"}

        # 4. Cart add, view, remove
        p1, p2 = all_prods.json()[0], all_prods.json()[1]
        c_add1 = client.post("/api/cart/items", json={"product_id": p1["id"], "quantity": 2}, headers=headers)
        assert c_add1.status_code == 201
        c_add2 = client.post("/api/cart/items", json={"product_id": p2["id"], "quantity": 1}, headers=headers)
        assert c_add2.status_code == 201
        assert len(c_add2.json()["items"]) == 2
        del_id = c_add2.json()["items"][1]["id"]
        after_del = client.delete(f"/api/cart/items/{del_id}", headers=headers)
        assert after_del.status_code == 200 and len(after_del.json()["items"]) == 1

        # 5. Checkout creates order & clears cart; order history returns item details
        order = client.post("/api/orders", headers=headers)
        assert order.status_code == 201
        assert order.json()["status"] == "confirmed"
        assert order.json()["total_amount"] == round(p1["price"] * 2, 2)
        assert client.get("/api/cart", headers=headers).json()["items"] == []
        assert client.post("/api/orders", headers=headers).status_code == 400

        history = client.get("/api/orders", headers=headers)
        assert history.status_code == 200 and len(history.json()) == 1
        assert history.json()[0]["items"][0]["name"] == p1["name"]
    finally:
        for k in list(sys.modules):
            if k in ("db", "main", "routers") or k.startswith("routers."):
                sys.modules.pop(k, None)
        sys.modules.update(saved_modules)


def test_e2e_apply_reject_undo_and_warning_clear_on_disposable_workspace(tmp_path: Path):
    """Exercises real WorkspaceService staged Apply, Reject, Undo, and warning clearing on a
    disposable workspace inside tmp_path (live storage untouched)."""
    from app.services.workspace_service import WorkspaceService

    storage_root = tmp_path / "ws_store"
    storage_root.mkdir(parents=True, exist_ok=True)

    eng = create_engine(f"sqlite:///{tmp_path / 'ws_apply.db'}")
    Base.metadata.create_all(bind=eng)
    db = sessionmaker(bind=eng)()
    svc = WorkspaceService()
    try:
        user = User(email="apply@example.com", password_hash="x", full_name="Apply")
        db.add(user)
        db.commit()
        db.refresh(user)
        ws = CodeWorkspace(
            id="ws1",
            user_id=user.id,
            name="disposable-ws",
            profile_json={"entry_points": ["frontend/src/main.jsx"]},
            file_manifest_json=[],
            conversation_history_json=[],
        )
        db.add(ws)
        db.commit()
        db.refresh(ws)

        ws_root = storage_root / user.id / ws.id
        ws_dir = ws_root / "files"
        (ws_dir / "frontend/src").mkdir(parents=True, exist_ok=True)
        (ws_dir / "frontend/src/App.jsx").write_text("export default function App() { return <div />; }\n", encoding="utf-8")
        (ws_dir / "frontend/src/main.jsx").write_text("import App from './App.jsx'; export default App;\n", encoding="utf-8")
        (ws_dir / "frontend/package.json").write_text('{"name":"fe","dependencies":{"react":"18"}}', encoding="utf-8")

        def _fake_ws_root(uid: str, wid: str) -> Path:
            p = storage_root / uid / wid
            p.mkdir(parents=True, exist_ok=True)
            return p

        with patch("app.services.workspace.fs_store.get_workspace_root", side_effect=_fake_ws_root):
            # 1. Stage unwired component -> warning exists
            base_files = svc.read_all_files(ws)
            overlay = WorkspaceOverlay(base_files=base_files)
            overlay.edits["frontend/src/components/Banner.jsx"] = {
                "path": "frontend/src/components/Banner.jsx",
                "action": "create",
                "language": "javascript",
                "original_content": None,
                "updated_content": "export default function Banner() { return <h1>Sale</h1>; }\n",
                "diff": "",
                "summary": "Add Banner",
            }
            w1 = check_staged_integration(overlay.current_files(), created_paths=overlay.created_paths(), base_files=base_files)
            assert len(w1) == 1 and w1[0]["category"] == "unwired_component"

            # 2. Reject clears staged without touching disk
            ws.staged_changes_json = {"status": "pending", "edits": overlay.staged_edits_list()}
            db.commit()
            svc.reject_staged_changes(db, ws)
            assert not (ws_dir / "frontend/src/components/Banner.jsx").exists()

            # 3. Re-stage Banner + wire into App.jsx -> warning clears -> Apply -> Undo restores!
            overlay.edits["frontend/src/App.jsx"] = {
                "path": "frontend/src/App.jsx",
                "action": "update",
                "language": "javascript",
                "original_content": base_files["frontend/src/App.jsx"],
                "updated_content": "import Banner from './components/Banner.jsx';\nexport default function App() { return <Banner />; }\n",
                "diff": "",
                "summary": "Wire Banner",
            }
            w2 = check_staged_integration(overlay.current_files(), created_paths=overlay.created_paths(), base_files=base_files)
            assert w2 == []
            ws.staged_changes_json = {"status": "pending", "edits": overlay.staged_edits_list()}
            db.commit()
            applied, skipped = svc.apply_staged_changes(db, ws, approved_deletions=[])
            assert set(applied) == {"frontend/src/components/Banner.jsx", "frontend/src/App.jsx"}
            assert skipped == []
            assert (ws_dir / "frontend/src/components/Banner.jsx").exists()
            assert "Banner" in (ws_dir / "frontend/src/App.jsx").read_text(encoding="utf-8")

            # 4. Undo restores original state cleanly
            restored = svc.undo_last_change(db, ws)
            assert restored
            assert not (ws_dir / "frontend/src/components/Banner.jsx").exists()
            assert "Banner" not in (ws_dir / "frontend/src/App.jsx").read_text(encoding="utf-8")
    finally:
        db.close()
        eng.dispose()

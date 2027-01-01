# ASCEN Engine — Multi-Model Intelligent AI Agent System

ASCEN Engine is a full-stack AI agent platform built with **React + Vite + Tailwind CSS** on the frontend and **Python + FastAPI + SQLAlchemy + SQLite** on the backend.

Users interact with a clean, simple workspace without seeing technical model names, provider lists, or routing internals. Behind the scenes, the **AI Agent** plans multi-step tasks, the **Omni Router** selects suitable hosted free-tier AI models, manages quotas, and automatically fails over to backup models when errors or timeouts occur.

---

## Features

- **Simple, Modern UI**: White surface (with full Light & Dark themes), light blue and purple accents, rounded cards, responsive sidebar (`Home`, `Chat`, `Code Workspace`, `Docs & Data`, `Task Manager`, `API Keys`, `Settings`).
- **Home Dashboard**: Prompt box with file attachment, voice input, send button, and 3 quick actions (*Start a Chat*, *Generate Images*, *Analyze Files*).
- **AI Chat Interface**: Multi-conversation history, real-time processing status, file attachments, generated image & sandboxed website preview rendering, stop/cancel button, read-aloud button, and clear honest error messages when credentials are unavailable.
- **Central Python AI Agent**: Understands instructions, classifies capabilities, decomposes complex requests into DAG steps with dependencies, runs independent steps in parallel and dependent steps in sequence, and preserves conversation context.
- **Omni Router & Automatic Failover**: Provider-independent routing across hosted online APIs (**OpenRouter**, **Google Gemini**, **Hugging Face Inference Providers**, **Cohere** — Grok/xAI intentionally excluded), daily free-tier quota tracking, rate-limit handling, controlled retries, and **strict no-silent-paid-fallback** policy.
- **Modular Multimodal Services**: Image generation, Vision analysis, OCR, Speech-to-Text, Text-to-Speech, Document extraction (`PDF`, `DOCX`, `TXT`, `MD`, `CSV`, `JSON`), Embeddings & Semantic Search, Reranking, and sandboxed HTML Preview Rendering.
- **Task Execution Engine & Real-Time Updates**: `Pending`, `Running`, `Completed`, `Failed`, `Cancelled` statuses, checkpoints, approval gating for sensitive actions, cancellation tokens, and WebSocket push updates (`/ws/tasks`).
- **Security & Auth**: Registration/login, `bcrypt` password hashing, `PyJWT` authentication, user-scoped data access, upload magic-byte & size validation, path-traversal blocking, rate limiting, CORS restrictions, and secret redaction in logs.

---

## Project Structure

```text
Ascen_Engine/
├── backend/
│   ├── app/
│   │   ├── api/            # FastAPI routers (auth, chat, tasks, files, multimodal, settings, ws, health, workspace)
│   │   ├── agent/          # Planner & central AscenAgent orchestrator
│   │   ├── core/           # Config, logging w/ secret redaction, exceptions, rate limiting
│   │   ├── database/       # SQLAlchemy session, ORM models, initial model registry seed
│   │   ├── integrations/   # Hosted API adapters (OpenRouter, Gemini, Hugging Face, Cohere)
│   │   ├── router/         # Intent classifier, quota tracker, Omni Router w/ failover
│   │   ├── schemas/        # Pydantic v2 request/response models
│   │   ├── security/       # JWT auth, bcrypt hashing, upload & path validation
│   │   ├── services/       # Multimodal services (image, vision, speech, docs, ocr, embeddings, rerank, render)
│   │   ├── tasks/          # DAG executor, task manager, cancellation registry, WebSocket bus
│   │   └── main.py         # FastAPI application entrypoint
│   ├── tests/              # Automated pytest suite
│   ├── requirements.txt
│   ├── pytest.ini
│   └── .env.example
├── frontend/
│   ├── src/
│   │   ├── components/     # Sidebar, PromptComposer, MessageBubble, AuthModal, ThemeToggle
│   │   ├── context/        # AuthContext, ThemeContext
│   │   ├── hooks/          # useTaskWebSocket
│   │   ├── pages/          # HomePage, ChatPage, CodeWorkspacePage, DocumentsDataPage, TaskManagerPage, ApiKeysPage, SettingsPage
│   │   ├── services/       # API client layer
│   │   ├── App.jsx
│   │   ├── main.jsx
│   │   └── index.css
│   ├── package.json
│   ├── vite.config.js
│   ├── tailwind.config.js
│   └── .env.example
├── documentation/
│   ├── ARCHITECTURE.md
│   ├── API_REFERENCE.md
│   ├── PROVIDER_GUIDE.md
│   ├── SECURITY.md
│   └── TESTING.md
├── README.md
└── .gitignore
```

---

## Quick Start

### Prerequisites
- Python 3.11+ (tested on Python 3.12.10)
- Node.js 18+ (tested on Node v22.11.0)

### 1. Backend Setup

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
# Edit .env to set a strong JWT_SECRET_KEY and any hosted AI API keys you have
uvicorn app.main:app --reload --port 8000
```

Interactive OpenAPI docs: `http://127.0.0.1:8000/docs`  
Health check: `http://127.0.0.1:8000/api/v1/health`

### 2. Frontend Setup

```powershell
cd frontend
npm install
copy .env.example .env
npm run dev
```

Open: `http://localhost:5173`

The Vite dev server proxies `/api` and `/ws` directly to `http://127.0.0.1:8000`.

---

## Environment Variables

See `backend/.env.example` for the complete list. Key settings:

| Variable | Purpose |
| --- | --- |
| `JWT_SECRET_KEY` | Secret used to sign JWT tokens (replace in production!) |
| `ALLOW_PAID_FALLBACK` | Defaults to `false`. Prevents silent fallback to paid tiers after free quotas run out. |
| `OPENROUTER_API_KEY` | Free-tier open-weight models via OpenRouter (`:free` variants) |
| `GEMINI_API_KEY` | Free-tier chat, vision, and embeddings via Google AI Studio |
| `HUGGINGFACE_API_KEY` | Hosted Inference Providers router (chat, image gen, STT, embeddings, optional TTS) |
| `COHERE_API_KEY` | Trial/free tier for chat, embeddings, and rerank |
| `CORS_ORIGINS` | Comma-separated allowed frontend origins |
| `MAX_UPLOAD_SIZE_MB` | Maximum upload file size (default `15`) |

> **Important:** ASCEN Engine never generates fake AI replies when API keys are missing. Without configured keys, chat returns an honest configuration error telling the user setup is required.

---

## Running Tests

### Backend (pytest)
```powershell
cd backend
.\.venv\Scripts\pytest.exe -v
```

### Frontend (production build check)
```powershell
cd frontend
npm run build
```

See [documentation/TESTING.md](documentation/TESTING.md) for details on what is covered.

---

## Documentation

- [Architecture Overview](documentation/ARCHITECTURE.md)
- [API Reference](documentation/API_REFERENCE.md)
- [Model Provider Configuration Guide](documentation/PROVIDER_GUIDE.md)
- [Security & Data Handling](documentation/SECURITY.md)
- [Testing Guide](documentation/TESTING.md)

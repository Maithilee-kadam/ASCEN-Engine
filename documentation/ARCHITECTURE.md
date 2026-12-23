# Architecture Overview

ASCEN Engine separates the user-facing experience from internal multi-model orchestration.

```mermaid
flowchart TD
    UI["React Frontend (Vite + Tailwind)"] -->|REST + JWT| API["FastAPI Backend"]
    UI -->|WebSocket /ws/tasks| WS["TaskEventBus"]
    API --> Agent["AscenAgent Orchestrator"]
    Agent --> Planner["TaskPlanner (DAG Builder)"]
    Agent --> Executor["TaskExecutor (Parallel & Sequential Waves)"]
    Executor --> Router["OmniRouter"]
    Router --> Quota["QuotaTracker (SQLite UsageRecords)"]
    Router --> P1["OpenRouter (Free Open-Weight)"]
    Router --> P2["Google Gemini (Free Tier)"]
    Router --> P3["Hugging Face Router"]
    Router --> P4["Cohere (Trial/Free Tier)"]
    Agent --> MM["Multimodal Services"]
    MM --> DB["SQLite (SQLAlchemy ORM)"]
    Executor --> WS
```

## Request Lifecycle

1. User submits a prompt (with optional files/images or voice transcript) from Home or Chat.
2. FastAPI validates the JWT token, rate limit, and request payload.
3. `AscenAgent` loads recent conversation history and extracted text from attached documents.
4. `TaskPlanner` builds either a single-step task or a multi-step DAG with dependencies.
5. `TaskExecutor` persists tasks and executes ready waves concurrently (`asyncio.gather`) while waiting on dependencies for sequential stages.
6. Each step calls `OmniRouter`, which checks provider configuration and daily free-tier quotas, skips exhausted or unconfigured providers, never silently falls back to paid models (`ALLOW_PAID_FALLBACK=false`), and fails over automatically on timeouts, HTTP 5xx, or 429 rate limits.
7. Every status update and checkpoint is persisted to SQLite and pushed to the user's browser over `/ws/tasks`.
8. Generated images or HTML code blocks are returned as structured artifacts and rendered safely in the chat UI.

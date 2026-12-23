# Testing Guide

## Backend Automated Test Suite

Run from `backend/`:

```powershell
.\.venv\Scripts\pytest.exe -v
```

Test modules:
- `tests/test_health_and_api.py` — Health checks, safe validation errors, Projects CRUD, Conversations CRUD, Tasks CRUD.
- `tests/test_auth_and_security.py` — Auth lifecycle, duplicate emails, invalid tokens, cross-user data isolation, dangerous/spoofed file uploads, verification that settings never expose model/provider names or keys, honest configuration error when API credentials are absent.
- `tests/test_omni_router.py` — Capability classification, missing credentials error, primary failure -> backup failover with preserved context, immediate failover on 429 rate limits, all-providers-failed handling, strict no-paid-fallback enforcement after free quota exhaustion.
- `tests/test_agent_and_tasks.py` — Simple vs. complex planning, parallel + sequential DAG execution, cycle detection, approval gating, multi-step agent orchestration, task cancellation.
- `tests/test_multimodal_services.py` — Document extraction & chunking, HTML preview sanitization, mocked image generation, vision analysis, STT, embeddings + semantic search, reranking.
- `tests/test_integration.py` — End-to-end flow: register -> project -> file upload -> chat with attachment -> HTML preview artifact -> task history -> WebSocket auth & connection.

## Frontend Verification

Build check from `frontend/`:

```powershell
npm run build
```

Note: Live third-party hosted AI API tests require valid keys in `backend/.env`. All automated tests mock upstream HTTP/provider calls so the suite runs deterministically without spending quotas or requiring real credentials.

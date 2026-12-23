# API Reference

Base prefix: `/api/v1` (Interactive OpenAPI docs available at `/docs`).

## Health
- `GET /health` and `GET /api/v1/health` — Returns service, database status, and boolean `ai_configured`.

## Authentication
- `POST /api/v1/auth/register` — Create account and receive JWT token.
- `POST /api/v1/auth/login` — Authenticate and receive JWT token.
- `GET /api/v1/auth/me` — Current user profile (protected).
- `PATCH /api/v1/auth/me` — Update display name and preferences.
- `POST /api/v1/auth/change-password` — Change password.

## Workspace Settings
- `GET /api/v1/settings/status` — Safe readiness status (`service_ready`, upload limit, preferences). Intentionally omits model names, provider names, and API keys.

## Conversations & Chat
- `GET /api/v1/conversations` — List user conversations (optional `?project_id=`).
- `POST /api/v1/conversations` — Create conversation.
- `GET /api/v1/conversations/{id}` — Conversation detail with messages.
- `PATCH /api/v1/conversations/{id}` — Rename conversation.
- `DELETE /api/v1/conversations/{id}` — Delete conversation.
- `POST /api/v1/conversations/{id}/messages` — Run `AscenAgent` on user message with optional `attachment_ids` and `mode` (`auto`, `image`, `analyze`, `plan`).

## Projects
- `GET /api/v1/projects`
- `POST /api/v1/projects`
- `GET /api/v1/projects/{id}`
- `PATCH /api/v1/projects/{id}`
- `DELETE /api/v1/projects/{id}`

## Tasks
- `GET /api/v1/tasks` — List user tasks (`?status_filter=&project_id=&include_subtasks=false`).
- `POST /api/v1/tasks` — Create task (optional `requires_approval`, `dependencies`, `auto_run`).
- `GET /api/v1/tasks/{id}` — Task detail with execution history and subtasks.
- `POST /api/v1/tasks/{id}/run` — Execute a pending approved task.
- `POST /api/v1/tasks/{id}/approve` — Approve a task gated by `requires_approval`.
- `POST /api/v1/tasks/{id}/cancel` — Stop a pending or running task.
- `DELETE /api/v1/tasks/{id}` — Delete task.

## Files
- `POST /api/v1/files/upload` — Multipart upload with validation and automatic text extraction.
- `GET /api/v1/files` — List user files.
- `GET /api/v1/files/{id}/download` — Download user-owned file (via `Authorization: Bearer` or `?token=`).
- `DELETE /api/v1/files/{id}` — Delete user-owned file.

## Multimodal
- `POST /api/v1/multimodal/image/generate`
- `POST /api/v1/multimodal/vision/analyze`
- `POST /api/v1/multimodal/ocr/extract`
- `POST /api/v1/multimodal/speech/transcribe`
- `POST /api/v1/multimodal/speech/synthesize`
- `POST /api/v1/multimodal/documents/{file_id}/index`
- `POST /api/v1/multimodal/search`
- `POST /api/v1/multimodal/rerank`
- `POST /api/v1/multimodal/render/preview`

## WebSocket
- `WS /ws/tasks?token=<jwt>` — Pushes user-scoped task events (`plan_created`, `task_created`, `task_running`, `task_completed`, `task_failed`, `task_cancelled`).

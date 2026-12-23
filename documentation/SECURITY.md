# Security & Data Handling

## Implemented Controls

- **Backend-only API keys**: Provider keys live exclusively in `backend/.env` and are never sent to the frontend.
- **Secret redaction**: `SecretRedactionFilter` strips Bearer tokens, known key prefixes, and configured secret values from log messages.
- **Authentication**: Passwords hashed with `bcrypt`; stateless `PyJWT` access tokens required on all non-health routes and WebSocket connections.
- **User data isolation**: Every database query and file access enforces `user_id == current_user.id`.
- **Upload validation**: Strict extension allowlist, dangerous-extension blocklist, MIME type verification, magic-byte validation for binary formats, size cap (`MAX_UPLOAD_SIZE_MB`), UUID stored filenames, and resolved-path containment preventing path traversal.
- **Sandboxed HTML previews**: Generated web previews receive a restrictive Content Security Policy and render inside `<iframe sandbox="allow-scripts">` (without `allow-same-origin`).
- **Rate limiting**: In-memory sliding-window middleware with tighter limits on chat/multimodal routes.
- **Approval gating**: Tasks created with `requires_approval: true` cannot execute until explicitly approved by the owning user.

## Limitations & External Provider Considerations

ASCEN Engine **does not claim zero data leakage**:

- Prompts, conversation context, and extracted text/images attached to requests are transmitted over HTTPS to whichever configured hosted AI provider handles the request.
- Free-tier API plans from some third-party providers may retain or log prompts for abuse monitoring or model improvement depending on their terms of service. Review each provider's privacy policy before sending confidential, regulated, or personal data.
- For production deployments, replace SQLite with PostgreSQL, use a distributed rate limiter (e.g., Redis), terminate TLS at a reverse proxy, set a strong random `JWT_SECRET_KEY`, and tighten `CORS_ORIGINS` to your exact HTTPS origin.
- Browser-based voice input (`SpeechRecognition`) and read-aloud (`speechSynthesis`) rely on the user's browser vendor implementation.

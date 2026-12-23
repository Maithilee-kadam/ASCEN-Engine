# ASCEN Engine — Security Hardening & Operations Guide

This guide documents completed hardening measures, ongoing dependency/secret verification commands, and operational procedures for ASCEN Engine.

---

## 1. Completed Secret & Vault Hardening

- **`JWT_SECRET_KEY` rotated** on `2026-12-22` to a 48-byte cryptographically random value stored in `backend/.env` (excluded via `.gitignore`).
- Windows ACLs on `backend/.env` restricted to `BUILTIN\Administrators`, `NT AUTHORITY\SYSTEM`, and the owning user account.
- All 4 `provider_api_keys` entries re-encrypted with the rotated Fernet key (`sha256("ascen-api-key-vault:" + JWT_SECRET_KEY)`).
- Production fail-closed guard enabled: `APP_ENV=production` refuses to start with the default `JWT_SECRET_KEY`.
- Pre-rotation backup preserved at `backend/data/backups/ascen_engine_pre_jwt_rotation_20261222_171301.db` (with `.sha256` checksum file).

> **Rule for future rotations:** Always back up `backend/data/ascen_engine.db` first and re-encrypt `provider_api_keys` inside a single transaction when changing `JWT_SECRET_KEY`. Never commit `.env`, `backend/.env`, or `backend/data/`.

---

## 2. Dependency Hygiene

Updated minimum secure bounds in `backend/requirements.txt`:
- `cryptography>=50.0.0,<52.0.0` (verified `51.0.1`)
- `pillow>=13.0.0,<14.0.0` (verified `13.0.0`; monitor for `CVE-2026-137940` patch even though `ImageMath`/TIFF are unused and blocked)
- `pypdf>=6.21.4,<8.0.0` (verified `7.4.2`)
- `pytest>=9.0.3,<10.0.0` (verified `9.2.0`)
- `pytest-asyncio>=1.0.0,<2.0.0` (verified `1.5.0`)

Frontend `npm audit`:
- Because the machine's configured `https://registry.npmmirror.com/` mirror returns `404 [NOT_IMPLEMENTED]` for `/security/audits/quick`, run audits explicitly against the official registry:
  ```powershell
  Set-Location s:\Ascensify\Ascen_Engine\frontend
  npm audit --registry=https://registry.npmjs.org
  ```

---

## 3. Environment & Deployment Hardening

- Keep `DEBUG=false` and `ALLOW_PAID_FALLBACK=false`.
- Set `APP_ENV=production` in production deployments.
- Restrict `CORS_ORIGINS` to exact production HTTPS origins (never `*`).
- Never serve `backend/data/` or `backend/.env` through Nginx, Vite, or static file mounts.
- Keep Vite production source maps disabled (`sourcemap: false`).
- Terminate TLS at a reverse proxy and enable `Strict-Transport-Security` (HSTS).

---

## 4. Authentication & Authorization Controls

- Passwords hashed with `bcrypt` (12 rounds).
- Single-use rotating refresh tokens stored in `auth_sessions`; revoked access token `jti` claims checked via `revoked_tokens`.
- `POST /api/v1/auth/change-password` revokes both all refresh sessions and the caller's active access token.
- Auth mutation endpoints (`/auth/login`, `/auth/register`, `/auth/change-password`) are rate-limited to `20 req/min` per IP.
- Cross-user ownership enforced across conversations, messages, projects, tasks, uploaded/generated files, API keys, and sandbox cancellations.
- Future production milestone: migrate SPA tokens from `localStorage` to `HttpOnly; Secure; SameSite=Strict` cookies with CSRF protection.

---

## 5. API Key, SSRF & File/Sandbox Hardening

- Provider `base_url` enforces HTTPS-only public hosts (`validate_safe_provider_url`); blocks embedded credentials, `localhost`, `.local`/`.internal`, cloud metadata IPs, and private/loopback/reserved IPs.
- Non-owner users cannot change `base_url` on providers holding another user's active key.
- Inline file downloads restricted to raster images (`image/png`, `image/jpeg`, `image/webp`, `image/gif`). `image/svg+xml` and all other files serve as `attachment` with `X-Content-Type-Options: nosniff` and `Content-Security-Policy: sandbox`.
- ZIP inspection (`load_files_from_zip`) normalizes backslashes, blocks `..`, absolute paths, Windows drive letters, and symlinks, and enforces `500`-file / `20 MB` limits.
- `AgentToolRegistry` exposes no shell or env-read tools and scopes file access strictly to `user_id`.
- Docker sandbox drops all Linux capabilities, runs as `65534:65534`, uses `--read-only`, disables networking by default (`--network none`), omits host secrets, and enforces owner checks on cancellation.

---

## 6. Logging, Redaction & Release Checklist

- `SecretRedactionFilter` masks Bearer headers, `?token=`/`?access_token=`/`?refresh_token=`/`?key=`/`?api_key=` query params, JWTs, `sk-`/`hf_`/`AIza`/`AQ.`/`co-` keys, and active dynamic DB secrets.
- `BaseAIProvider._safe_error_text()` sanitizes upstream exception text before creating `internal_detail`.

Run before every release:

```powershell
# Backend full security & regression suite
Set-Location s:\Ascensify\Ascen_Engine\backend
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe -m pip_audit

# Frontend audit & production build
Set-Location s:\Ascensify\Ascen_Engine\frontend
npm audit --registry=https://registry.npmjs.org
npm run build
```

Before initializing or pushing a Git repository, verify `.gitignore` excludes `.env`, `backend/.env`, `backend/data/`, `*.db`, `node_modules/`, and `dist/`, and consider adding `gitleaks` in pre-commit/CI.

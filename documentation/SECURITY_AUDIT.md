# ASCEN Engine — Security Audit Report

**Audit & Verification Date:** 2026-12-22  
**Scope:** Backend (`backend/app`), Frontend (`frontend/src` & `frontend/dist`), SQLite vault & schema metadata, file/archive storage, sandbox runner, AI agent tool guards, logging, Omni Router, Python & npm dependencies, and filesystem secret scan.  
**Policy:** Defensive audit only. Zero actual secrets, tokens, passwords, or keys are printed in this report.

---

## 1. Executive Status Summary

| Severity | Original | Fixed / Closed | Accepted / Open |
|---|---:|---:|---:|
| **Critical** | 2 | **2** (SEC-01 SSRF fix + SEC-02 `JWT_SECRET_KEY` rotated & vault re-encrypted) | 0 |
| **High** | 2 | **2** (SEC-03 cross-user API key isolation + SEC-04 SVG XSS fix) | 0 |
| **Medium** | 5 | **5** (SEC-05..SEC-09) | 0 |
| **Low** | 2 | 0 | **2** (SEC-10, SEC-11 — mitigated & documented) |
| **Dependency Advisories (Python)** | 4 packages (135 unique / 195 raw) | **3 packages fixed** (134 unique closed) | **1 upstream unpatched** (`pillow 13.0.0 CVE-2026-137940`, not reachable) |
| **Dependency Advisories (Frontend)** | 0 (mirror 404 resolved via official registry) | **0** | 0 |
| **Git Repository** | Absent (no `.git`) | Filesystem secret scan completed (`0` real secrets in source) | No commit history to scan until Git is initialized |

---

## 2. Application Security Findings

### Fixed — Critical & High
- **SEC-01 (Critical — FIXED):** SSRF & API key exfiltration via unvalidated provider `base_url` (`backend/app/schemas/api_key.py`, `backend/app/api/api_keys.py`). Fixed with HTTPS-only `validate_safe_provider_url()` blocking loopback, private, link-local, metadata IPs, embedded credentials, and cross-user `base_url` redirection.
- **SEC-02 (Critical — FIXED):** Default `JWT_SECRET_KEY` active at runtime (`backend/app/core/config.py`, `backend/app/main.py`). Rotated to a cryptographically secure 48-byte (`64`-char) key in ACL-restricted `backend/.env` (excluded via `.gitignore`), re-encrypted all 4 `provider_api_keys` rows atomically with verified SHA-256 backup, revoked old `auth_sessions`, confirmed old JWTs rejected (`401`), confirmed `APP_ENV=production` starts with rotated secret and fails closed with default secret.
- **SEC-03 (High — FIXED):** Cross-user API key visibility/mutation/deletion in `backend/app/api/api_keys.py`. Scoped `GET`, `POST` deactivation, `PATCH`, and `DELETE` strictly to `created_by_user_id == current_user.id` (with `admin` override).
- **SEC-04 (High — FIXED):** Stored XSS risk via inline `image/svg+xml` in `backend/app/api/files.py`. Inline serving restricted to raster formats (`image/png`, `image/jpeg`, `image/webp`, `image/gif`); SVGs and all other files served as `attachment` with `X-Content-Type-Options: nosniff` and `Content-Security-Policy: sandbox`.

### Fixed — Medium
- **SEC-05 (Medium — FIXED):** Added global security headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Permissions-Policy: camera=(), geolocation=()`, `Cache-Control: no-store` on `/api/v1/auth` and `/api/v1/api-keys`) in `backend/app/main.py`, plus `20 req/min` brute-force limit on `/auth/login`, `/auth/register`, and `/auth/change-password` in `backend/app/core/rate_limit.py`.
- **SEC-06 (Medium — FIXED):** `POST /api/v1/auth/change-password` now revokes the caller's active access token `jti` as well as all refresh sessions (`backend/app/api/auth.py`).
- **SEC-07 (Medium — FIXED):** Extended `SecretRedactionFilter` (`backend/app/core/logging.py`) to redact `key=`, `api_key=`, `AQ.*`, and `co-*` patterns; added `_safe_error_text()` in `BaseAIProvider._map_http_error()` (`backend/app/integrations/base.py`).
- **SEC-08 (Medium — FIXED):** Hardened `ProjectVerifier.load_files_from_zip()` (`backend/app/sandbox/project_verifier.py`) against backslash traversal, Windows drive letters, symlinks, `>500` files, and `>20 MB` uncompressed payloads.
- **SEC-09 (Medium — FIXED):** Added owner tracking (`_active_owners`) and enforcement in `DockerSandboxRunner.cancel_execution()` (`backend/app/sandbox/docker_runner.py`, `backend/app/api/agent.py`).

### Remaining Low-Severity Findings (Mitigated & Accepted for Current Architecture)
- **SEC-10 (Low — Accepted):** Access/refresh JWTs are stored in browser `localStorage` (`frontend/src/services/api.js`) and passed as query parameters on `/ws/tasks?token=` and `/files/{id}/download?token=`.
  - *Impact:* An XSS vulnerability could steal tokens from `localStorage`; query tokens could appear in proxy logs if unredacted.
  - *Mitigations in place:* Zero `dangerouslySetInnerHTML`/`innerHTML`/`eval` in `frontend/src`, React Markdown sanitization, `SecretRedactionFilter` masking `?token=`, `Referrer-Policy: no-referrer`, and `Cache-Control: no-store`.
  - *Acceptance rationale:* Required for SPA headerless `<img src>` / WebSocket flows without rewriting authentication into `HttpOnly` cookie CSRF architecture. Recommended as a future production milestone.
- **SEC-11 (Low — Accepted):** `enrich_model_configs_with_usage()` (`backend/app/router/model_metadata.py`) reads coarse daily `UsageRecord` success/error status across the workspace to render provider-level `Ready` / `Daily quota exhausted` badges in the routing table.
  - *Impact:* In multi-user deployments sharing provider keys, a user could infer whether a shared provider hit a daily quota today.
  - *Mitigations in place:* Zero prompts, responses, API keys, or other users' token counts are exposed; `ProviderApiKey` records themselves are strictly isolated per owner (SEC-03).
  - *Acceptance rationale:* Reflects actual shared free-tier provider health accurately without leaking private user data.

---

## 3. Python Dependency Audit (`pip-audit`)

### Before Remediation (`4` vulnerable packages — `135` unique / `195` raw advisories)
| Package | Old Version | Unique Advisories | Min Safe Version | Status |
|---|---|---:|---|---|
| `cryptography` | `45.0.7` | 7 | `50.0.0` | Upgraded → **`51.0.1`** |
| `pillow` | `11.3.0` | 60 | `13.0.0` | Upgraded → **`13.0.0`** |
| `pypdf` | `5.9.0` | 67 | `6.21.4` | Upgraded → **`7.4.2`** |
| `pytest` | `8.4.2` | 1 | `9.0.3` | Upgraded → **`9.2.0`** (+ `pytest-asyncio` → **`1.5.0`**) |

### After Remediation
- `pip check`: **`No broken requirements found.`**
- Vault compatibility verified: All 4 existing encrypted rows in `provider_api_keys` decrypt cleanly under `cryptography 51.0.1` without re-encryption.
- **1 remaining unpatched upstream advisory:**
  - `pillow 13.0.0` — **`CVE-2026-137940`** (`fix_versions: []`). Issue involves `PIL.ImageMath` integer divide/modulo overflow (`INT32_MIN / -1`) on crafted mode-`I` TIFF images.
  - *Reachability:* **Not reachable** in ASCEN Engine (`ImageMath` is never imported/called anywhere in `backend/app/`, and TIFF uploads/outputs are rejected by both `validate_upload()` and `validate_image_bytes()`).

---

## 4. Frontend Dependency Audit (`npm audit`)
- **Cause of previous 404:** Configured registry is `https://registry.npmmirror.com/`, which does not implement `/-/npm/v1/security/audits/quick` (`HTTP 404 [NOT_IMPLEMENTED]`).
- **Result via official registry (`npm audit --registry=https://registry.npmjs.org --json`):**
  - Audited **`285`** packages (`112` prod, `172` dev, `53` optional, `2` peer).
  - **`critical: 0`, `high: 0`, `moderate: 0`, `low: 0`, `info: 0`, `total: 0`.**

---

## 5. Git & Secret Scanning
- **Git repository status:** No `.git` directory found in `s:\Ascensify\Ascen_Engine`, `s:\Ascensify`, or `s:\`. No Git repository was initialized or modified.
- **Filesystem scan:** Scanned **`135`** source, config, script, and doc files (excluding `.venv`, `node_modules`, `dist`, `data/`, `backups/`).
  - **Non-example `.env` files:** `backend\.env` only (ACL-locked, excluded by `.gitignore`, never printed).
  - **Real secrets in production code (`backend/app`, `frontend/src`, `documentation`, `README.md`):** **`0`**.
  - **Regex matches (`22`):** All 22 are strictly synthetic dummy strings inside test files (`backend/tests/test_api_keys_dynamic.py`, `test_auth_and_security.py`, `test_sandbox_and_project_verification.py`, `test_security_audit.py`).

---

## 6. Test Evidence

| Verification Check | Result | Evidence |
|---|---|---|
| Full backend suite (`pytest -v`) | **PASS** | **`122 passed, 1 warning in 21.81s`** (`pytest 9.2.0` / `pytest-asyncio 1.5.0`) |
| Cross-user isolation (HTTP & WS) | **PASS** | `test_full_cross_user_isolation_conversations_projects_tasks_files_usage` + `test_cross_user_api_key_isolation_and_base_url_hijack_blocked` + `test_cross_user_sandbox_cancel_denied` |
| File & archive security | **PASS** | `test_svg_served_as_attachment_with_security_headers`, `test_zip_slip_backslash_drive_and_symlink_blocked`, `test_file_zip_bomb_and_malicious_filename_sanitization`, `test_file_upload_security`, `test_storage_path_traversal_and_sibling_prefix_blocked` |
| AI agent & prompt injection guards | **PASS** | `test_ai_agent_tool_and_prompt_injection_guards`, `test_docker_args_enforce_strict_isolation_and_zero_host_secrets`, `test_static_security_scan_detects_secrets_and_unsafe_code` |
| SSRF, headers, rate limits, redaction | **PASS** | `test_ssrf_provider_base_url_rejected`, `test_security_headers_and_auth_no_store`, `test_auth_login_rate_limit_enforced`, `test_secret_redaction_in_logs_and_provider_errors` |
| Frontend production build (`npm run build`) | **PASS** | `✓ built in 4.22s` (`dist/assets/index-BI5qo7CI.js`, `636.10 kB`, `0` source maps) |
| Frontend `npm audit` (official registry) | **PASS** | **`0` vulnerabilities** (`285` total deps) |
| Backend `pip-audit` | **1 unpatched upstream** | `pillow 13.0.0 CVE-2026-137940` (`fix=[]`, `ImageMath`/TIFF unreachable) |

---

## 7. Known Limitations & Recommended Next Actions
1. **Monitor `pillow`** for a release patching `CVE-2026-137940` and upgrade once available.
2. **Restart the running FastAPI backend** so the live process loads the upgraded `cryptography 51.0.1`, `pillow 13.0.0`, and `pypdf 7.4.2` libraries.
3. **Run `npm audit --registry=https://registry.npmjs.org`** (or update the npm registry if desired) in CI/CD because `npmmirror.com` does not support the audit endpoint.
4. **Before initializing Git:** confirm `.gitignore` blocks `.env`, `backend/.env`, `backend/data/`, and `*.db`, and enable pre-commit secret scanning (`gitleaks`).
5. **Production authentication roadmap:** consider migrating SPA tokens from `localStorage` to `HttpOnly; Secure; SameSite=Strict` cookies with CSRF protection.

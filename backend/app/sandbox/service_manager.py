"""Lifecycle-managed isolated Docker service container manager.

Security invariants:
- Two-step server-verified, single-use SHA-256 approval (300s TTL, user/workspace scoped).
- Only pinned allowlisted images from `runtime_registry` may be started.
- Non-root (65534:65534), read-only rootfs, dropped Linux capabilities,
  no-new-privileges, IPC none, CPU/memory/PID limits, zero Docker socket.
- Network disabled (`--network none`) by default.
- Separate explicitly approved permissions:
  * `allow_inter_service_network`: attaches ONLY to a workspace-scoped `--internal`
    bridge (`ascen-int-<hash>`), blocking outbound internet (verified ENETUNREACH).
  * `allow_outbound_network`: attaches to a workspace-scoped outbound bridge
    (`ascen-ext-<hash>`), NEVER inferred from port or preview requests.
  * `allow_loopback_preview`: publishes `-p 127.0.0.1:<ephemeral>:<container_port>`.
    On Docker Desktop, `--internal` blocks host `-p` publishing (verified 10061),
    so loopback preview requires explicit `allow_outbound_network=True` approval.
- Zero host execution fallback when Docker is unavailable.
- Collision-resistant network names + `ascen.managed=true` ownership labels for safe
  startup reconciliation, workspace deletion cleanup, and graceful shutdown.
"""

import asyncio
import hashlib
import hmac
import json
import os
import re
import socket
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationError
from app.core.logging import logger
from app.database.models import CodeWorkspace, RuntimePullApproval, WorkspaceServiceInstance
from app.sandbox.docker_runner import (
    DockerSandboxRunner,
    create_subprocess_compat,
    docker_runner,
    filter_safe_env,
    get_docker_semaphore,
    minimal_docker_env,
    redact_secrets,
    resolve_docker_binary,
    resolve_runtime_profile,
    run_process_bounded,
    validate_sandbox_command,
)
from app.sandbox.runtime_registry import is_allowlisted_image
from app.sandbox.startup_diagnoser import diagnose_container_failure, extract_safe_template_env
from app.services.workspace_service import WorkspaceService, workspace_service

APPROVAL_TTL_SECONDS = 300
RECONCILE_STARTING_GRACE_SECONDS = 300
MAX_PORT_BIND_RETRIES = 5
MAX_CLEANUP_RETRIES = 3
_SAFE_SERVICE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,48}$")
_SAFE_SUBDIR_RE = re.compile(r"^(?:\.|[a-zA-Z0-9._-]+(?:/[a-zA-Z0-9._-]+)*)$")
_PORT_COLLISION_RE = re.compile(r"(?i)(port is already allocated|address already in use|bind.*failed)")

_WORKSPACE_LOCKS: dict[str, asyncio.Lock] = {}


def _ws_lock(workspace_id: str) -> asyncio.Lock:
    lock = _WORKSPACE_LOCKS.get(workspace_id)
    if lock is None:
        lock = asyncio.Lock()
        _WORKSPACE_LOCKS[workspace_id] = lock
    return lock


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _db_owner_id(db: Optional[Session] = None) -> str:
    """Stable short identifier for the backing DB so separate processes/tests never reap each other's containers."""
    raw = ""
    if db is not None:
        try:
            raw = str(db.get_bind().url)
        except Exception:
            raw = ""
    if not raw:
        raw = str(get_settings().DATABASE_URL or "")
    if raw in ("sqlite://", "sqlite:///:memory:"):
        return f"mem-{os.getpid()}"
    return hashlib.sha256(f"ascen-db:{raw}".encode("utf-8")).hexdigest()[:16]


def workspace_network_name(workspace_id: str, *, outbound: bool = False) -> str:
    """Collision-resistant, sanitized Docker network name unique per workspace and egress mode."""
    digest = hashlib.sha256(f"ascen-net:{workspace_id}:{int(outbound)}".encode("utf-8")).hexdigest()[:20]
    prefix = "ascen-ext" if outbound else "ascen-int"
    return f"{prefix}-{digest}"


def compute_service_hash(
    *,
    user_id: str,
    workspace_id: str,
    service_name: str,
    subdir: str,
    runtime: str,
    image: str,
    command: str,
    container_port: Optional[int],
    allow_inter_service_network: bool,
    allow_outbound_network: bool,
    allow_loopback_preview: bool,
    cpu_limit: str,
    memory_limit: str,
    pids_limit: int,
    tmpfs_size: str,
    extra_env: Optional[dict[str, str]] = None,
) -> str:
    safe_env = filter_safe_env(extra_env)
    env_sig = ",".join(f"{k}={safe_env[k]}" for k in sorted(safe_env.keys()))
    payload = "|".join([
        user_id,
        workspace_id,
        service_name,
        subdir,
        runtime,
        image,
        command.strip(),
        str(container_port or 0),
        str(int(bool(allow_inter_service_network))),
        str(int(bool(allow_outbound_network))),
        str(int(bool(allow_loopback_preview))),
        str(cpu_limit),
        str(memory_limit),
        str(int(pids_limit)),
        str(tmpfs_size),
        env_sig,
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _pick_free_loopback_port(exclude: Optional[set[int]] = None) -> int:
    blocked = exclude or set()
    for _ in range(10):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])
        if port not in blocked:
            return port
    raise ValidationError("Could not allocate a free loopback port.")


def _check_tcp_port(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


_MEM_LIMIT_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgKMG]?)[bB]?\s*$")


def _parse_memory_limit_bytes(limit: Optional[str]) -> int:
    if not limit:
        return 0
    m = _MEM_LIMIT_RE.match(str(limit))
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2).lower()
    mult = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}.get(unit, 1)
    return int(val * mult)


def _max_cpu_limit(*limits: Optional[str]) -> str:
    best = "1.0"
    best_val = 0.0
    for lim in limits:
        if not lim:
            continue
        try:
            val = float(str(lim).strip())
        except ValueError:
            continue
        if val > best_val:
            best_val = val
            best = str(lim).strip()
    return best


def _max_memory_limit(*limits: Optional[str]) -> str:
    best = "512m"
    best_bytes = 0
    for lim in limits:
        if not lim:
            continue
        parsed = _parse_memory_limit_bytes(lim)
        if parsed > best_bytes:
            best_bytes = parsed
            best = str(lim).strip()
    return best


async def _check_http_ready(host: str, port: int, timeout: float = 15.0) -> bool:
    try:
        import httpx
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as hclient:
            hresp = await hclient.get(f"http://{host}:{int(port)}/")
            return hresp.status_code < 500
    except Exception:
        return False


_SAFE_PKG_NAME_RE = re.compile(r"^(?:@[a-z0-9][a-z0-9._-]*/)?[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_PY_MOD_NOT_FOUND_RE = re.compile(r"ModuleNotFoundError:\s*No module named ['\"]([a-zA-Z0-9_.-]+)['\"]")
_NODE_MOD_NOT_FOUND_RE = re.compile(r"(?:Cannot find module|Cannot find package)\s+['\"]((?:@[a-z0-9._-]+/)?[a-zA-Z0-9._-]+)['\"]")
_NPM_NOTARGET_RE = re.compile(
    r"No matching version found for\s+((?:@[a-z0-9][a-z0-9._-]*/)?[a-zA-Z0-9][a-zA-Z0-9._-]*)@[^\s.;]+",
    re.IGNORECASE,
)
_KNOWN_PY_MOD_TO_PKG: dict[str, str] = {
    "email_validator": "email-validator",
    "multipart": "python-multipart",
    "jose": "python-jose[cryptography]",
    "jwt": "PyJWT",
    "dotenv": "python-dotenv",
    "yaml": "PyYAML",
    "PIL": "Pillow",
    "cv2": "opencv-python",
    "sklearn": "scikit-learn",
    "bs4": "beautifulsoup4",
    "psycopg2": "psycopg2-binary",
}


def _extract_missing_dependency_package(runtime: str, logs_text: str) -> Optional[str]:
    """Extracts a single strictly validated missing package name from container logs."""
    text = logs_text or ""
    low = text.lower()
    rt = (runtime or "").lower()
    if rt == "python":
        if 'requires "python-multipart"' in low or ("python-multipart" in low and "not installed" in low):
            return "python-multipart"
        if "email-validator is not installed" in low:
            return "email-validator"
        m = _PY_MOD_NOT_FOUND_RE.search(text)
        if m:
            raw_mod = m.group(1).split(".", 1)[0].strip()
            mapped = _KNOWN_PY_MOD_TO_PKG.get(raw_mod, raw_mod)
            base_name = mapped.split("[", 1)[0]
            if _SAFE_PKG_NAME_RE.match(base_name):
                return mapped
    elif rt == "node":
        m = _NODE_MOD_NOT_FOUND_RE.search(text)
        if m:
            pkg = m.group(1).strip()
            if not pkg.startswith(".") and "/" not in pkg.lstrip("@").split("/", 1)[-1] and _SAFE_PKG_NAME_RE.match(pkg):
                return pkg
    return None


def _is_local_python_module(base: Path, package_name: str) -> bool:
    """Returns True if package_name matches a local directory or .py file under base."""
    raw = (package_name or "").split("[", 1)[0].split(".", 1)[0].strip()
    if not raw:
        return False
    candidates = {raw.lower(), raw.lower().replace("-", "_")}
    try:
        for entry in base.iterdir():
            name_low = entry.name.lower()
            if entry.is_dir() and name_low in candidates:
                return True
            if entry.is_file() and name_low.endswith(".py") and name_low[:-3] in candidates:
                return True
    except OSError:
        return False
    return False


def _append_missing_dependency_to_manifest(
    safe_dir: Path,
    subdir: str,
    runtime: str,
    package_name: str,
) -> Optional[str]:
    """Safely adds a missing dependency to the workspace's requirements.txt or package.json.

    Returns the relative manifest path if modified, else None.
    """
    rt = (runtime or "").lower()
    base = (safe_dir / subdir).resolve() if subdir and subdir != "." else safe_dir.resolve()
    try:
        base.relative_to(safe_dir.resolve())
    except ValueError:
        return None

    if rt == "python":
        if _is_local_python_module(base, package_name):
            return None
        req_path = (base / "requirements.txt").resolve()
        try:
            req_path.relative_to(safe_dir.resolve())
        except ValueError:
            return None
        if not req_path.is_file():
            return None
        content = req_path.read_text(encoding="utf-8", errors="replace")
        pkg_key = package_name.split("[", 1)[0].strip().lower().replace("_", "-")
        existing_keys = set()
        for line in content.splitlines():
            clean = line.strip()
            if not clean or clean.startswith("#"):
                continue
            name_part = re.split(r"[=<>!~\[;\s]", clean, maxsplit=1)[0].strip().lower().replace("_", "-")
            if name_part:
                existing_keys.add(name_part)
        if pkg_key in existing_keys:
            return None
        eol = "\r\n" if "\r\n" in content else "\n"
        if content and not content.endswith(("\n", "\r\n")):
            updated = f"{content}{eol}{package_name}{eol}"
        elif content:
            updated = f"{content}{package_name}{eol}"
        else:
            updated = f"{package_name}{eol}"
        req_path.write_text(updated, encoding="utf-8")
        return req_path.relative_to(safe_dir.resolve()).as_posix()

    if rt == "node":
        pkg_path = (base / "package.json").resolve()
        try:
            pkg_path.relative_to(safe_dir.resolve())
        except ValueError:
            return None
        if not pkg_path.is_file():
            return None
        try:
            data = json.loads(pkg_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        deps = data.setdefault("dependencies", {})
        dev_deps = data.get("devDependencies") or {}
        if not isinstance(deps, dict) or package_name in deps or package_name in dev_deps:
            return None
        deps[package_name] = "latest"
        pkg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return pkg_path.relative_to(safe_dir.resolve()).as_posix()

    return None


def _extract_invalid_npm_dependency(logs_text: str) -> Optional[str]:
    """Extracts a validated npm package name from an ETARGET/notarget install failure."""
    m = _NPM_NOTARGET_RE.search(logs_text or "")
    if not m:
        return None
    pkg = m.group(1).strip()
    if _SAFE_PKG_NAME_RE.match(pkg):
        return pkg
    return None


def _is_npm_package_referenced(base: Path, package_name: str, pkg_data: dict[str, Any]) -> bool:
    """Returns True if package_name is imported/required in source/config or invoked in scripts."""
    scripts = pkg_data.get("scripts")
    if isinstance(scripts, dict):
        script_tok_re = re.compile(rf"(?<![\w@/-]){re.escape(package_name)}(?![\w/-])")
        if any(isinstance(v, str) and script_tok_re.search(v) for v in scripts.values()):
            return True

    esc = re.escape(package_name)
    import_re = re.compile(
        rf"""(?:from\s+["']{esc}(?:/[^"']*)?["']|require\s*\(\s*["']{esc}(?:/[^"']*)?["']\s*\)|import\s*\(\s*["']{esc}(?:/[^"']*)?["']\s*\)|import\s+["']{esc}(?:/[^"']*)?["'])""",
    )
    skip_dirs = {"node_modules", ".next", ".git", "dist", "build", ".ascen_cache", "__pycache__"}
    code_exts = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".css", ".scss"}
    for fpath in base.rglob("*"):
        if any(part in skip_dirs for part in fpath.parts):
            continue
        if not fpath.is_file() or fpath.suffix.lower() not in code_exts:
            continue
        try:
            if fpath.stat().st_size > 262_144:
                continue
            text = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if import_re.search(text):
            return True
    return False


def _remove_unused_invalid_npm_dependency(
    safe_dir: Path,
    subdir: str,
    package_name: str,
) -> Optional[str]:
    """Removes an unreferenced package causing npm ETARGET from package.json.

    Refuses to remove any package that is still imported/required in source files or scripts.
    Returns the relative package.json path if modified, else None.
    """
    base = (safe_dir / subdir).resolve() if subdir and subdir != "." else safe_dir.resolve()
    try:
        base.relative_to(safe_dir.resolve())
    except ValueError:
        return None
    pkg_path = (base / "package.json").resolve()
    try:
        pkg_path.relative_to(safe_dir.resolve())
    except ValueError:
        return None
    if not pkg_path.is_file():
        return None
    try:
        data = json.loads(pkg_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    in_deps = isinstance(data.get("dependencies"), dict) and package_name in data["dependencies"]
    in_dev = isinstance(data.get("devDependencies"), dict) and package_name in data["devDependencies"]
    if not in_deps and not in_dev:
        return None
    if _is_npm_package_referenced(base, package_name, data):
        return None

    if in_deps:
        data["dependencies"].pop(package_name, None)
    if in_dev:
        data["devDependencies"].pop(package_name, None)
    pkg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return pkg_path.relative_to(safe_dir.resolve()).as_posix()


def _build_sibling_preview_env(
    db: Session,
    *,
    workspace_id: str,
    current_service_id: str,
    current_service_name: str,
    current_runtime: str,
    base_env: Optional[dict[str, str]],
) -> dict[str, str]:
    """Auto-wires dynamic loopback preview URLs/CORS between sibling services in a workspace."""
    merged = dict(base_env or {})
    siblings = (
        db.query(WorkspaceServiceInstance)
        .filter(
            WorkspaceServiceInstance.workspace_id == workspace_id,
            WorkspaceServiceInstance.id != current_service_id,
            WorkspaceServiceInstance.status.in_(("running", "starting", "awaiting_approval", "stopped")),
        )
        .all()
    )
    active_siblings = [
        s for s in siblings
        if getattr(s, "status", "running") in ("running", "starting") and s.host_port
    ]
    rt_low = (current_runtime or "").lower()
    name_low = (current_service_name or "").lower()
    is_fe = "front" in name_low or "web" in name_low or "ui" in name_low or rt_low == "node"
    is_be = "back" in name_low or "api" in name_low or "server" in name_low or rt_low in ("python", "java", "go", "rust", "dotnet", "php")

    def _is_backend_sibling(s: Any) -> bool:
        return (
            (s.service_name or "").lower() in ("backend", "api", "server")
            or (s.runtime or "").lower() in ("python", "java", "go", "rust", "dotnet", "php")
        )

    if is_fe:
        be_sib = next((s for s in active_siblings if _is_backend_sibling(s)), None)
        if be_sib is None:
            be_sib = next(
                (
                    s for s in siblings
                    if _is_backend_sibling(s) and s.service_name and s.container_port
                ),
                None,
            )
        if be_sib is not None:
            if be_sib.host_port:
                be_url = f"http://127.0.0.1:{int(be_sib.host_port)}"
                merged.setdefault("VITE_API_URL", be_url)
                merged.setdefault("NEXT_PUBLIC_API_URL", be_url)
            # Server-side Vite proxy runs INSIDE the frontend container, where 127.0.0.1
            # is the frontend itself — prefer the persistent Docker network alias
            # (`service_name`) so startup order and backend restarts never stale out the target URL.
            proxy_target: Optional[str] = None
            if getattr(be_sib, "allow_inter_service_network", False) and be_sib.service_name and be_sib.container_port:
                proxy_target = f"http://{be_sib.service_name}:{int(be_sib.container_port)}"
            elif be_sib.container_name and be_sib.container_port:
                proxy_target = f"http://{be_sib.container_name}:{int(be_sib.container_port)}"
            elif be_sib.service_name and be_sib.container_port:
                proxy_target = f"http://{be_sib.service_name}:{int(be_sib.container_port)}"
            elif be_sib.host_port:
                proxy_target = f"http://host.docker.internal:{int(be_sib.host_port)}"
            if proxy_target:
                merged.setdefault("VITE_API_PROXY_TARGET", proxy_target)

    if is_be and "CORS_ORIGINS" not in merged:
        origins = [
            "http://localhost:5173",
            "http://localhost:3000",
            "http://127.0.0.1:5173",
            "http://127.0.0.1:3000",
        ]
        for s in active_siblings:
            if s.host_port and (
                "front" in (s.service_name or "").lower()
                or "web" in (s.service_name or "").lower()
                or (s.runtime or "").lower() == "node"
            ):
                orig = f"http://127.0.0.1:{int(s.host_port)}"
                if orig not in origins:
                    origins.append(orig)
        cors_val = ",".join(origins)
        if len(cors_val) <= 256:
            merged["CORS_ORIGINS"] = cors_val

    return filter_safe_env(merged)


def _readiness_timeout_for_command(command: Optional[str]) -> float:
    cmd = (command or "").lower()
    has_ssr_build = any(
        k in cmd
        for k in ("next dev", "next start", "next build", "nuxt dev", "ng serve", "remix dev")
    )
    if has_ssr_build:
        return 150.0
    has_slow_build = any(
        k in cmd
        for k in ("mvn", "spring-boot", "gradle", "cargo", "dotnet", "sbt", "go run")
    )
    if has_slow_build:
        return 120.0
    has_install = any(k in cmd for k in ("install", "ci &&", "restore"))
    return 90.0 if has_install else 45.0


_INSTALL_PREFIX_RE = re.compile(
    r"^\s*(?:pip3?\s+install|npm\s+(?:ci|install)|pnpm\s+install|yarn\s+install|composer\s+install)\b",
    re.IGNORECASE,
)


def _split_install_and_start(command: str) -> tuple[Optional[str], str]:
    """Splits '<install_cmd> && <start_cmd>' so cold dependency installation runs in prepare phase."""
    if "&&" not in (command or ""):
        return None, command
    head, tail = command.split("&&", 1)
    head_s, tail_s = head.strip(), tail.strip()
    if head_s and tail_s and _INSTALL_PREFIX_RE.match(head_s):
        return head_s, tail_s
    return None, command


def _ensure_missing_node_deps_install(command: str, workspace_dir: Path, subdir: str) -> str:
    """Prepends ``npm install --no-audit --no-fund &&`` when declared package.json deps are missing from node_modules.

    Prevents stale ``node_modules`` trees (e.g., when repair/UI injection adds ``lucide-react``
    after an earlier install) from failing Vite with ``Failed to resolve import``.
    """
    if not command:
        return command
    if re.search(r"\b(?:npm\s+(?:install|i|ci)|yarn\s+install|pnpm\s+install)\b", command, re.IGNORECASE):
        return command
    if not re.search(r"\b(?:npm\s+run\s+|vite\b|next\b|node\b|npx\b)", command, re.IGNORECASE):
        return command
    try:
        base = workspace_dir.resolve()
        sub = (subdir or ".").strip().strip("/")
        target = (base if sub in ("", ".") else (base / sub)).resolve()
        target.relative_to(base)
        pkg_path = target / "package.json"
        if not pkg_path.is_file():
            return command
        pkg_data = json.loads(pkg_path.read_text(encoding="utf-8", errors="ignore"))
        if not isinstance(pkg_data, dict):
            return command
        deps = {
            **(pkg_data.get("dependencies") if isinstance(pkg_data.get("dependencies"), dict) else {}),
            **(pkg_data.get("devDependencies") if isinstance(pkg_data.get("devDependencies"), dict) else {}),
        }
        if not deps:
            return command
        nm_dir = target / "node_modules"
        missing = [
            name for name in deps
            if name and not (nm_dir / Path(*name.split("/"))).exists()
        ]
        if not missing:
            return command
    except Exception:
        return command
    logger.info(f"Prepending npm install for {len(missing)} missing package(s) in {sub}: {', '.join(sorted(missing)[:6])}")
    return f"npm install --no-audit --no-fund && {command}"


def _prefer_warm_npm_install(command: str, workspace_dir: Path, subdir: str) -> str:
    """Rewrites 'npm ci' to 'npm install --no-audit --no-fund' when node_modules already exists.

    Avoids deleting and reinstalling a warm node_modules tree on every dev server restart,
    which routinely consumes 60s+ of the 90s service readiness budget.
    """
    if not command or not re.search(r"\bnpm\s+ci\b", command, re.IGNORECASE):
        return command
    try:
        base = workspace_dir.resolve()
        sub = (subdir or ".").strip().strip("/")
        target = (base if sub in ("", ".") else (base / sub)).resolve()
        target.relative_to(base)
        if not (target / "node_modules").is_dir():
            return command
    except Exception:
        return command
    return re.sub(r"\bnpm\s+ci\b", "npm install --no-audit --no-fund", command, count=1, flags=re.IGNORECASE)


def _serialize_service(row: WorkspaceServiceInstance) -> dict[str, Any]:
    preview_url = (
        f"http://127.0.0.1:{row.host_port}"
        if row.status == "running" and row.host_port and row.allow_loopback_preview
        else None
    )
    return {
        "id": row.id,
        "workspace_id": row.workspace_id,
        "service_name": row.service_name,
        "subdir": row.subdir,
        "runtime": row.runtime,
        "image": row.image,
        "command": row.command,
        "container_name": row.container_name,
        "network_name": row.network_name,
        "network_enabled": bool(row.network_enabled),
        "allow_inter_service_network": bool(row.allow_inter_service_network),
        "allow_outbound_network": bool(row.allow_outbound_network),
        "allow_loopback_preview": bool(row.allow_loopback_preview),
        "extra_env": filter_safe_env((row.config_json or {}).get("extra_env")),
        "container_port": row.container_port,
        "host_port": row.host_port,
        "preview_url": preview_url,
        "status": row.status,
        "health_status": row.health_status,
        "error_message": row.error_message,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "approved_at": row.approved_at.isoformat() if row.approved_at else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "stopped_at": row.stopped_at.isoformat() if row.stopped_at else None,
    }


class WorkspaceServiceManager:
    """Manages isolated lifecycle-managed containers per workspace."""

    def __init__(
        self,
        runner: Optional[DockerSandboxRunner] = None,
        ws_service: Optional[WorkspaceService] = None,
    ) -> None:
        self.runner = runner or docker_runner
        self.ws_service = ws_service or workspace_service

    def list_services(self, db: Session, *, user_id: str, workspace_id: str) -> list[dict[str, Any]]:
        rows = (
            db.query(WorkspaceServiceInstance)
            .filter(
                WorkspaceServiceInstance.user_id == user_id,
                WorkspaceServiceInstance.workspace_id == workspace_id,
            )
            .order_by(WorkspaceServiceInstance.created_at.desc())
            .limit(30)
            .all()
        )
        return [_serialize_service(r) for r in rows]

    def get_service_detail(self, db: Session, *, user_id: str, workspace_id: str, service_id: str) -> dict[str, Any]:
        row = self._get_owned(db, user_id=user_id, workspace_id=workspace_id, service_id=service_id)
        return _serialize_service(row)

    def _get_owned(self, db: Session, *, user_id: str, workspace_id: str, service_id: str) -> WorkspaceServiceInstance:
        row = (
            db.query(WorkspaceServiceInstance)
            .filter(
                WorkspaceServiceInstance.id == service_id,
                WorkspaceServiceInstance.user_id == user_id,
                WorkspaceServiceInstance.workspace_id == workspace_id,
            )
            .first()
        )
        if not row:
            raise NotFoundError("Service instance not found for this user and workspace.")
        return row

    async def _ensure_workspace_network(
        self,
        network_name: str,
        *,
        workspace_id: str,
        outbound: bool = False,
        owner_db: Optional[str] = None,
    ) -> tuple[bool, bool]:
        """Returns (ok, created_now). Fails closed if creation fails."""
        docker_bin = resolve_docker_binary()
        if not docker_bin:
            return False, False
        async with get_docker_semaphore():
            try:
                insp = await create_subprocess_compat(
                    docker_bin, "network", "inspect", network_name,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=minimal_docker_env(),
                )
                await run_process_bounded(insp, timeout_seconds=8)
                if insp.returncode == 0:
                    return True, False

                args = [docker_bin, "network", "create", "--driver", "bridge"]
                if not outbound:
                    args.append("--internal")
                args.extend([
                    "--label", "ascen.managed=true",
                    "--label", f"ascen.workspace_id={workspace_id}",
                    "--label", f"ascen.outbound={'true' if outbound else 'false'}",
                    "--label", f"ascen.owner_db={owner_db or _db_owner_id()}",
                    network_name,
                ])
                create = await create_subprocess_compat(
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=minimal_docker_env(),
                )
                _, err_b = await run_process_bounded(create, timeout_seconds=12)
                if create.returncode == 0:
                    logger.info(f"Created workspace network {network_name} (outbound={outbound})")
                    return True, True
                logger.warning(
                    f"Failed creating workspace network {network_name}: "
                    f"{redact_secrets(err_b.decode('utf-8', errors='replace'))[:200]}"
                )
                return False, False
            except (asyncio.TimeoutError, OSError) as exc:
                logger.warning(f"Network create error [{network_name}]: {type(exc).__name__}")
                return False, False

    async def _remove_network_if_unused(self, network_name: str) -> bool:
        docker_bin = resolve_docker_binary()
        if not docker_bin or not network_name:
            return False
        for attempt in range(MAX_CLEANUP_RETRIES):
            try:
                proc = await create_subprocess_compat(
                    docker_bin, "network", "rm", network_name,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=minimal_docker_env(),
                )
                rc = await asyncio.wait_for(proc.wait(), timeout=8)
                if rc == 0:
                    logger.info(f"Removed unused workspace network {network_name}")
                    return True
            except (asyncio.TimeoutError, OSError):
                pass
            if attempt < MAX_CLEANUP_RETRIES - 1:
                await asyncio.sleep(0.25)
        return False

    def _ensure_workspace_runtime_cache(
        self,
        user_id: str,
        workspace_id: str,
        runtime_key: str,
        profile: dict[str, Any],
    ) -> tuple[Optional[tuple[Path, str]], bool]:
        """Returns ((host_cache_dir, container_cache_path), is_cold) for workspace-scoped runtime caches.

        Security invariants:
        - Strictly scoped inside the authenticated user's workspace root (never shared across users/workspaces).
        - Rejects invalid runtime keys, symlinks, and path traversal escaping the workspace root.
        """
        mount_path = profile.get("cache_mount_path")
        if not mount_path:
            return None, False
        clean_rt = (runtime_key or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9_]{1,32}", clean_rt):
            raise ValidationError("Invalid runtime cache identifier.")
        ws_files_dir = self.ws_service.get_files_dir(user_id, workspace_id)
        ws_root = ws_files_dir.parent
        safe_ws_root = self.runner.validate_workspace_path(user_id, ws_root)
        cache_base = ws_root / ".ascen_cache"
        if cache_base.is_symlink():
            raise ValidationError("Workspace cache base path cannot be a symlink.")
        cache_dir = cache_base / clean_rt
        if cache_dir.is_symlink():
            raise ValidationError("Runtime cache directory cannot be a symlink.")
        resolved_base = cache_base.resolve()
        resolved_dir = cache_dir.resolve()
        try:
            resolved_base.relative_to(safe_ws_root)
            resolved_dir.relative_to(resolved_base)
        except ValueError:
            raise ValidationError("Runtime cache path escapes workspace scope.")
        is_cold = not resolved_dir.exists() or not any(
            p.name != "sqlite-tmp" for p in resolved_dir.iterdir()
        )
        cache_dir.mkdir(parents=True, exist_ok=True)
        # Re-validate after mkdir to prevent TOCTOU symlink substitution
        if cache_base.is_symlink() or cache_dir.is_symlink():
            raise ValidationError("Runtime cache path cannot be a symlink.")
        java_opts = str((profile.get("cache_env") or {}).get("JAVA_TOOL_OPTIONS") or "")
        m_sq = re.search(r"-Dorg\.sqlite\.tmpdir=([^\s]+)", java_opts)
        if m_sq:
            mount_s = str(mount_path).rstrip("/")
            target_s = m_sq.group(1).strip()
            if target_s.startswith(f"{mount_s}/"):
                rel_sub = target_s[len(mount_s) + 1:].strip("/")
                if re.fullmatch(r"[A-Za-z0-9._-]+", rel_sub) and rel_sub not in (".", ".."):
                    sqlite_tmp = cache_dir / rel_sub
                    if sqlite_tmp.is_symlink():
                        raise ValidationError("SQLite temp directory cannot be a symlink.")
                    resolved_sq = sqlite_tmp.resolve()
                    try:
                        resolved_sq.relative_to(resolved_dir)
                    except ValueError:
                        raise ValidationError("SQLite temp directory escapes runtime cache scope.")
                    sqlite_tmp.mkdir(parents=True, exist_ok=True)
                    if sqlite_tmp.is_symlink():
                        raise ValidationError("SQLite temp directory cannot be a symlink.")
                    try:
                        # Dedicated workspace-scoped tmp dir must be writable by container UID 65534:65534
                        os.chmod(sqlite_tmp, 0o1777)
                    except OSError:
                        pass
        return (cache_dir.resolve(), str(mount_path)), is_cold

    async def _run_prepare_step(
        self,
        *,
        workspace_id: str,
        user_id: str,
        service_id: str,
        service_name: str,
        workspace_dir: Path,
        subdir: str,
        image: str,
        profile: dict[str, Any],
        prepare_command: str,
        network_name: Optional[str],
        allow_inter_service_network: bool,
        allow_outbound_network: bool,
        cpu_limit: str,
        memory_limit: str,
        pids_limit: int,
        tmpfs_size: str,
        extra_env: Optional[dict[str, str]],
        cache_mount: Optional[tuple[Path, str]],
        owner_db: Optional[str] = None,
    ) -> tuple[bool, Optional[str]]:
        """Runs a bounded, isolated one-shot prepare/dependency-warmup container before service startup."""
        docker_bin = resolve_docker_binary() or "docker"
        prep_name = f"ascen-prep-{service_id[:12]}-{uuid.uuid4().hex[:6]}"
        args = self._build_service_docker_args(
            container_name=prep_name,
            workspace_id=workspace_id,
            user_id=user_id,
            service_id=service_id,
            service_name=service_name,
            workspace_dir=workspace_dir,
            subdir=subdir,
            image=image,
            profile=profile,
            command=prepare_command,
            allow_inter_service_network=allow_inter_service_network,
            allow_outbound_network=allow_outbound_network,
            allow_loopback_preview=False,
            network_name=network_name,
            host_port=None,
            container_port=None,
            cpu_limit=cpu_limit,
            memory_limit=memory_limit,
            pids_limit=pids_limit,
            tmpfs_size=tmpfs_size,
            extra_env=extra_env,
            cache_mount=cache_mount,
            owner_db=owner_db,
        )
        try:
            async with get_docker_semaphore():
                proc = await create_subprocess_compat(
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=minimal_docker_env(),
                )
                _, stderr_b = await run_process_bounded(proc, timeout_seconds=25)
            if proc.returncode != 0:
                err_txt = redact_secrets(stderr_b.decode("utf-8", errors="replace"))[:480]
                return False, err_txt or "Failed to start dependency preparation container."

            wait_proc = await create_subprocess_compat(
                docker_bin, "wait", prep_name,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=minimal_docker_env(),
            )
            wait_out, _ = await run_process_bounded(wait_proc, timeout_seconds=240)
            exit_str = wait_out.decode("utf-8", errors="replace").strip().splitlines()[-1] if wait_out else ""
            if exit_str == "0":
                return True, None
            logs_tail = await self._fetch_container_logs_tail(docker_bin, prep_name)
            diag = diagnose_container_failure(logs_tail, exit_code=exit_str or "1", oom_killed=False)
            return False, f"[{diag['category']}] {diag['summary']} {diag['recommended_action']}"[:480]
        except asyncio.TimeoutError:
            return False, "[health_check_timeout] Dependency preparation timed out after 240s."
        except OSError as exc:
            return False, f"Dependency preparation failed ({type(exc).__name__})."
        finally:
            await self.runner._force_remove_container(prep_name)

    def _build_service_docker_args(
        self,
        *,
        container_name: str,
        workspace_id: str,
        user_id: str,
        service_id: str,
        service_name: str,
        workspace_dir: Any,
        subdir: str,
        image: str,
        profile: dict[str, Any],
        command: str,
        allow_inter_service_network: bool,
        allow_outbound_network: bool,
        allow_loopback_preview: bool,
        network_name: Optional[str],
        host_port: Optional[int],
        container_port: Optional[int],
        cpu_limit: str,
        memory_limit: str,
        pids_limit: int,
        tmpfs_size: str,
        extra_env: Optional[dict[str, str]] = None,
        cache_mount: Optional[tuple[Path, str]] = None,
        owner_db: Optional[str] = None,
    ) -> list[str]:
        if not is_allowlisted_image(image):
            raise ValidationError(f"Unsupported service image: {image}")
        if (allow_inter_service_network or allow_outbound_network) and not network_name:
            raise ValidationError("Workspace-scoped network name is required; global default bridge is forbidden.")
        if allow_loopback_preview and not allow_outbound_network:
            raise ValidationError(
                "Docker Desktop blocks host loopback port publishing on --internal networks. "
                "Loopback preview requires explicit allow_outbound_network=true approval."
            )
        docker_bin = resolve_docker_binary() or "docker"
        workdir = "/workspace" if subdir in ("", ".") else f"/workspace/{subdir.strip('/')}"
        safe_tmpfs = tmpfs_size if tmpfs_size in ("64m", "128m", "256m") else "128m"
        net_arg = network_name if (allow_inter_service_network or allow_outbound_network) else "none"

        args = [
            docker_bin, "run",
            "-d",
            "--name", container_name,
            "--label", "ascen.managed=true",
            "--label", f"ascen.user_id={user_id}",
            "--label", f"ascen.workspace_id={workspace_id}",
            "--label", f"ascen.service_id={service_id}",
            "--label", f"ascen.owner_db={owner_db or _db_owner_id()}",
            "--cpus", str(cpu_limit),
            "--memory", str(memory_limit),
            "--memory-swap", str(memory_limit),
            "--pids-limit", str(int(pids_limit)),
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--user", "65534:65534",
            "--ipc", "none",
            "--read-only",
            "--tmpfs", f"/tmp:rw,noexec,nosuid,size={safe_tmpfs}",
            "--network", net_arg,
            "-e", "HOME=/tmp",
            "-v", f"{workspace_dir.resolve()}:/workspace:rw",
            "-w", workdir,
        ]
        if cache_mount is not None:
            args.extend(["-v", f"{cache_mount[0].resolve()}:{cache_mount[1]}:rw"])
        if net_arg != "none":
            args.extend(["--network-alias", service_name])
        # STRICT LOOPBACK ONLY for web preview — never bind 0.0.0.0
        if allow_loopback_preview and host_port and container_port:
            args.extend(["-p", f"127.0.0.1:{int(host_port)}:{int(container_port)}"])
        # Trusted runtime cache_env always wins so user extra_env cannot redirect cache/loader vars
        merged_env = {
            **filter_safe_env(extra_env, allow_runtime_overrides=False),
            **filter_safe_env(profile.get("cache_env"), allow_runtime_overrides=True),
        }
        for key_s, val_s in merged_env.items():
            args.extend(["-e", f"{key_s}={val_s}"])
        if any("docker.sock" in str(a).lower() for a in args):
            raise ValidationError("Docker socket exposure is strictly forbidden.")
        args.append(image)
        args.extend([*profile["shell"], command])
        return args

    async def start_service(
        self,
        db: Session,
        *,
        ws: CodeWorkspace,
        user_id: str,
        service_name: str,
        command: str,
        runtime: str = "node",
        subdir: str = ".",
        container_port: Optional[int] = None,
        allow_inter_service_network: bool = False,
        allow_outbound_network: bool = False,
        allow_loopback_preview: bool = False,
        extra_env: Optional[dict[str, str]] = None,
        approved: bool = False,
        approval_service_id: Optional[str] = None,
        command_hash: Optional[str] = None,
    ) -> dict[str, Any]:
        clean_name = (service_name or "app").strip()
        if not _SAFE_SERVICE_NAME_RE.match(clean_name):
            raise ValidationError("Service name must be 1-49 alphanumeric, hyphen, or underscore characters.")
        clean_sub = (subdir or ".").strip().replace("\\", "/").strip("/") or "."
        if ".." in clean_sub or not _SAFE_SUBDIR_RE.match(clean_sub):
            raise ValidationError("Invalid service subdirectory.")
        clean_cmd = validate_sandbox_command(command)
        rt_key, profile = resolve_runtime_profile(runtime)
        if container_port is not None and not (1 <= int(container_port) <= 65535):
            raise ValidationError("Container port must be between 1 and 65535.")
        if allow_loopback_preview and not container_port:
            raise ValidationError("container_port is required when allow_loopback_preview is enabled.")
        if allow_loopback_preview and not allow_outbound_network:
            raise ValidationError(
                "Docker Desktop blocks host loopback port publishing on --internal networks (verified ENETUNREACH/10061). "
                "To publish a loopback preview port, explicitly request allow_outbound_network=true."
            )

        cfg = get_settings()
        cpu_limit = str(cfg.SANDBOX_CPU_LIMIT)
        memory_limit = _max_memory_limit(profile.get("memory_limit"), cfg.SANDBOX_MEMORY_LIMIT)
        pids_limit = int(profile.get("pids_limit") or cfg.SANDBOX_PIDS_LIMIT)
        tmpfs_size = str(profile.get("tmpfs_size") or "128m")
        if tmpfs_size not in ("64m", "128m", "256m"):
            tmpfs_size = "128m"
        any_net = bool(allow_inter_service_network or allow_outbound_network)

        clean_extra_env = filter_safe_env(extra_env, allow_runtime_overrides=False)
        expected_hash = compute_service_hash(
            user_id=user_id,
            workspace_id=ws.id,
            service_name=clean_name,
            subdir=clean_sub,
            runtime=rt_key,
            image=profile["image"],
            command=clean_cmd,
            container_port=int(container_port) if container_port else None,
            allow_inter_service_network=bool(allow_inter_service_network),
            allow_outbound_network=bool(allow_outbound_network),
            allow_loopback_preview=bool(allow_loopback_preview),
            cpu_limit=cpu_limit,
            memory_limit=memory_limit,
            pids_limit=pids_limit,
            tmpfs_size=tmpfs_size,
            extra_env=clean_extra_env,
        )

        # Step 1: persist pending service approval record
        if not approved:
            dup = (
                db.query(WorkspaceServiceInstance)
                .filter(
                    WorkspaceServiceInstance.workspace_id == ws.id,
                    WorkspaceServiceInstance.service_name == clean_name,
                    WorkspaceServiceInstance.subdir == clean_sub,
                    WorkspaceServiceInstance.status.in_(("starting", "running")),
                )
                .first()
            )
            if dup is not None:
                raise ValidationError(
                    f"Duplicate service prevented: '{clean_name}' in '{clean_sub}' is already {dup.status}."
                )
            existing_pending = (
                db.query(WorkspaceServiceInstance)
                .filter(
                    WorkspaceServiceInstance.workspace_id == ws.id,
                    WorkspaceServiceInstance.user_id == user_id,
                    WorkspaceServiceInstance.service_name == clean_name,
                    WorkspaceServiceInstance.subdir == clean_sub,
                    WorkspaceServiceInstance.command_hash == expected_hash,
                    WorkspaceServiceInstance.status == "awaiting_approval",
                )
                .order_by(WorkspaceServiceInstance.created_at.desc())
                .first()
            )
            if existing_pending is not None:
                exp_utc = _as_utc(existing_pending.created_at)
                if exp_utc is not None and (_utcnow() - exp_utc) <= timedelta(seconds=APPROVAL_TTL_SECONDS):
                    out = _serialize_service(existing_pending)
                    out["command_hash"] = expected_hash
                    out["expires_at"] = (exp_utc + timedelta(seconds=APPROVAL_TTL_SECONDS)).isoformat()
                    return out
            row = WorkspaceServiceInstance(
                workspace_id=ws.id,
                user_id=user_id,
                service_name=clean_name,
                subdir=clean_sub,
                runtime=rt_key,
                image=profile["image"],
                command=clean_cmd,
                command_hash=expected_hash,
                network_enabled=any_net,
                allow_inter_service_network=bool(allow_inter_service_network),
                allow_outbound_network=bool(allow_outbound_network),
                allow_loopback_preview=bool(allow_loopback_preview),
                config_json={
                    "cpu_limit": cpu_limit,
                    "memory_limit": memory_limit,
                    "pids_limit": pids_limit,
                    "tmpfs_size": tmpfs_size,
                    "extra_env": filter_safe_env(extra_env),
                },
                container_port=int(container_port) if container_port else None,
                status="awaiting_approval",
                health_status="unknown",
                error_message="Explicit user approval is required before starting this service container.",
            )
            db.add(row)
            db.commit()
            db.refresh(row)
            out = _serialize_service(row)
            out["command_hash"] = expected_hash
            out["expires_at"] = (_as_utc(row.created_at) + timedelta(seconds=APPROVAL_TTL_SECONDS)).isoformat()
            return out

        # Step 2: verify single-use server-persisted approval
        if not approval_service_id or not command_hash:
            raise ValidationError("approval_service_id and command_hash are required.")
        row = self._get_owned(db, user_id=user_id, workspace_id=ws.id, service_id=approval_service_id)
        if row.status != "awaiting_approval":
            reason_suffix = f" Reason: {row.error_message}" if row.error_message else ""
            logger.warning(
                "[SERVICE] approval_rejected id=%s name=%s status=%s reason=%s",
                row.id,
                row.service_name,
                row.status,
                row.error_message or "-",
            )
            raise ValidationError(
                f"Service approval cannot be used (current status: {row.status}).{reason_suffix}"
            )
        created_utc = _as_utc(row.created_at)
        if created_utc is None or (_utcnow() - created_utc) > timedelta(seconds=APPROVAL_TTL_SECONDS):
            row.status = "cancelled"
            row.error_message = "Service approval expired."
            row.stopped_at = _utcnow()
            db.commit()
            raise ValidationError("Service approval has expired.")
        if (
            not hmac.compare_digest(str(command_hash).strip(), row.command_hash)
            or not hmac.compare_digest(expected_hash, row.command_hash)
            or row.runtime != rt_key
            or row.image != profile["image"]
            or row.command != clean_cmd
            or row.subdir != clean_sub
            or row.service_name != clean_name
            or bool(row.allow_inter_service_network) != bool(allow_inter_service_network)
            or bool(row.allow_outbound_network) != bool(allow_outbound_network)
            or bool(row.allow_loopback_preview) != bool(allow_loopback_preview)
            or row.container_port != (int(container_port) if container_port else None)
        ):
            raise ValidationError("Service approval verification failed: parameters or hash mismatch.")

        async with _ws_lock(ws.id):
            # Prevent duplicate active service instances for the same (service_name, subdir)
            dup = (
                db.query(WorkspaceServiceInstance)
                .filter(
                    WorkspaceServiceInstance.workspace_id == ws.id,
                    WorkspaceServiceInstance.service_name == clean_name,
                    WorkspaceServiceInstance.subdir == clean_sub,
                    WorkspaceServiceInstance.status.in_(("starting", "running")),
                )
                .first()
            )
            if dup is not None:
                raise ValidationError(
                    f"Duplicate service prevented: '{clean_name}' in '{clean_sub}' is already {dup.status}."
                )
            # Enforce configurable active-service caps atomically under workspace lock
            ws_active = (
                db.query(WorkspaceServiceInstance)
                .filter(
                    WorkspaceServiceInstance.workspace_id == ws.id,
                    WorkspaceServiceInstance.status.in_(("starting", "running")),
                )
                .count()
            )
            if ws_active >= int(cfg.SANDBOX_MAX_SERVICES_PER_WORKSPACE):
                raise ValidationError(
                    f"Workspace active service limit reached ({cfg.SANDBOX_MAX_SERVICES_PER_WORKSPACE}). Stop an existing service first."
                )
            user_active = (
                db.query(WorkspaceServiceInstance)
                .filter(
                    WorkspaceServiceInstance.user_id == user_id,
                    WorkspaceServiceInstance.status.in_(("starting", "running")),
                )
                .count()
            )
            if user_active >= int(cfg.SANDBOX_MAX_SERVICES_PER_USER):
                raise ValidationError(
                    f"User active service limit reached ({cfg.SANDBOX_MAX_SERVICES_PER_USER}). Stop an existing service first."
                )

            claimed = (
                db.query(WorkspaceServiceInstance)
                .filter(
                    WorkspaceServiceInstance.id == row.id,
                    WorkspaceServiceInstance.user_id == user_id,
                    WorkspaceServiceInstance.workspace_id == ws.id,
                    WorkspaceServiceInstance.status == "awaiting_approval",
                )
                .update(
                    {"status": "starting", "approved_at": _utcnow(), "error_message": None},
                    synchronize_session=False,
                )
            )
            db.commit()
            if claimed != 1:
                raise ValidationError("Service approval has already been used.")
            db.refresh(row)

            network_name: Optional[str] = None
            created_network = False
            try:
                avail = await self.runner.detect_availability_async()
                if not avail.get("available"):
                    row.status = "sandbox_unavailable"
                    row.error_message = avail.get("reason", "Docker unavailable.")
                    row.stopped_at = _utcnow()
                    db.commit()
                    db.refresh(row)
                    return _serialize_service(row)

                ws_files_dir = self.ws_service.get_files_dir(user_id, ws.id)
                safe_dir = self.runner.validate_workspace_path(user_id, ws_files_dir)

                owner_db = _db_owner_id(db)
                if any_net:
                    network_name = workspace_network_name(ws.id, outbound=bool(allow_outbound_network))
                    net_ok, created_network = await self._ensure_workspace_network(
                        network_name,
                        workspace_id=ws.id,
                        outbound=bool(allow_outbound_network),
                        owner_db=owner_db,
                    )
                    if not net_ok:
                        row.status = "failed"
                        row.health_status = "unhealthy"
                        row.error_message = "Failed to create isolated workspace Docker network (fail-closed)."
                        row.stopped_at = _utcnow()
                        db.commit()
                        db.refresh(row)
                        return _serialize_service(row)

                tried_ports: set[int] = set()
                last_err = ""
                safe_extra_env = _build_sibling_preview_env(
                    db,
                    workspace_id=ws.id,
                    current_service_id=row.id,
                    current_service_name=row.service_name,
                    current_runtime=rt_key,
                    base_env=filter_safe_env(extra_env) or filter_safe_env((row.config_json or {}).get("extra_env")),
                )
                cache_mount, cache_is_cold = self._ensure_workspace_runtime_cache(
                    user_id, ws.id, rt_key, profile
                )
                install_part, start_part = _split_install_and_start(row.command)
                prep_cmd = profile.get("prepare_command") or install_part
                active_cmd = _ensure_missing_node_deps_install(
                    _prefer_warm_npm_install(row.command, safe_dir, row.subdir),
                    safe_dir,
                    row.subdir,
                )
                if allow_outbound_network and cache_is_cold and prep_cmd:
                    prep_ok, prep_err = await self._run_prepare_step(
                        workspace_id=ws.id,
                        user_id=user_id,
                        service_id=row.id,
                        service_name=row.service_name,
                        workspace_dir=safe_dir,
                        subdir=row.subdir,
                        image=row.image,
                        profile=profile,
                        prepare_command=str(prep_cmd),
                        network_name=network_name,
                        allow_inter_service_network=bool(allow_inter_service_network),
                        allow_outbound_network=bool(allow_outbound_network),
                        cpu_limit=cpu_limit,
                        memory_limit=memory_limit,
                        pids_limit=pids_limit,
                        tmpfs_size=tmpfs_size,
                        extra_env=safe_extra_env,
                        cache_mount=cache_mount,
                        owner_db=owner_db,
                    )
                    if not prep_ok:
                        if created_network and network_name:
                            await self._remove_network_if_unused(network_name)
                        row.status = "failed"
                        row.health_status = "unhealthy"
                        row.container_name = None
                        row.network_name = None
                        row.host_port = None
                        row.error_message = prep_err or "Dependency preparation failed."
                        row.stopped_at = _utcnow()
                        db.commit()
                        db.refresh(row)
                        return _serialize_service(row)
                    if install_part and not profile.get("prepare_command"):
                        active_cmd = start_part
            except Exception as exc:
                logger.warning(
                    "[SERVICE] prestart_error id=%s name=%s exc=%s",
                    row.id,
                    row.service_name,
                    type(exc).__name__,
                )
                if created_network and network_name:
                    await self._remove_network_if_unused(network_name)
                row.status = "failed"
                row.health_status = "unhealthy"
                row.container_name = None
                row.network_name = None
                row.host_port = None
                row.error_message = f"Service container failed before launch ({type(exc).__name__})."
                row.stopped_at = _utcnow()
                db.commit()
                db.refresh(row)
                return _serialize_service(row)

            recovery_attempts = 0
            max_recovery_attempts = 2
            dep_recovered = False
            attempts = MAX_PORT_BIND_RETRIES if (allow_loopback_preview and row.container_port) else 1
            attempt = 0
            started_result: Optional[dict[str, Any]] = None
            stale_fe_ids: list[str] = []
            while attempt < attempts:
                attempt += 1
                container_name = f"ascen-svc-{row.id[:12]}-{uuid.uuid4().hex[:6]}"
                host_port = (
                    _pick_free_loopback_port(tried_ports)
                    if (allow_loopback_preview and row.container_port)
                    else None
                )
                if host_port is not None:
                    tried_ports.add(host_port)
                # Persist planned container/network identity before launch so startup reconciliation tracks in-flight starts
                row.container_name = container_name
                row.network_name = network_name
                row.host_port = host_port
                db.commit()
                args = self._build_service_docker_args(
                    container_name=container_name,
                    workspace_id=ws.id,
                    user_id=user_id,
                    service_id=row.id,
                    service_name=row.service_name,
                    workspace_dir=safe_dir,
                    subdir=row.subdir,
                    image=row.image,
                    profile=profile,
                    command=active_cmd,
                    allow_inter_service_network=bool(allow_inter_service_network),
                    allow_outbound_network=bool(allow_outbound_network),
                    allow_loopback_preview=bool(allow_loopback_preview),
                    network_name=network_name,
                    host_port=host_port,
                    container_port=row.container_port,
                    cpu_limit=cpu_limit,
                    memory_limit=memory_limit,
                    pids_limit=pids_limit,
                    tmpfs_size=tmpfs_size,
                    extra_env=safe_extra_env,
                    cache_mount=cache_mount,
                    owner_db=owner_db,
                )
                try:
                    async with get_docker_semaphore():
                        proc = await create_subprocess_compat(
                            *args,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                            env=minimal_docker_env(),
                        )
                        _, stderr_b = await run_process_bounded(proc, timeout_seconds=25)
                    if proc.returncode == 0:
                        ready_timeout = _readiness_timeout_for_command(active_cmd)
                        ready, health_st, err_code, err_msg, captured_logs = await self._wait_for_service_readiness_with_logs(
                            container_name=container_name,
                            host_port=host_port,
                            timeout_seconds=ready_timeout,
                        )
                        if not ready:
                            if captured_logs:
                                cfg_meta = dict(row.config_json or {})
                                cfg_meta["last_logs"] = captured_logs[-6000:]
                                row.config_json = cfg_meta
                            await self.runner._force_remove_container(container_name)
                            if recovery_attempts < max_recovery_attempts:
                                if err_code == "lockfile_mismatch" and "npm ci" in active_cmd:
                                    recovery_attempts += 1
                                    active_cmd = active_cmd.replace("npm ci", "npm install --no-audit --no-fund", 1)
                                    row.command = active_cmd
                                    logger.info(f"Auto-recovery {recovery_attempts}/2 [{row.id[:8]}]: npm ci -> npm install")
                                    attempts = max(attempts, attempt + 1)
                                    continue
                                if err_code == "missing_env_var":
                                    tmpl_env = extract_safe_template_env(self.ws_service.read_all_files(ws), row.subdir)
                                    new_env = {k: v for k, v in tmpl_env.items() if k not in safe_extra_env}
                                    if new_env:
                                        recovery_attempts += 1
                                        safe_extra_env.update(new_env)
                                        logger.info(f"Auto-recovery {recovery_attempts}/2 [{row.id[:8]}]: applied safe .env.example defaults")
                                        attempts = max(attempts, attempt + 1)
                                        continue
                                if err_code == "missing_dependency" and not dep_recovered and allow_outbound_network:
                                    missing_pkg = _extract_missing_dependency_package(
                                        rt_key, f"{err_msg or ''}\n{captured_logs or ''}"
                                    )
                                    svc_base = (safe_dir / row.subdir).resolve() if row.subdir and row.subdir != "." else safe_dir.resolve()
                                    if missing_pkg and rt_key == "python" and _is_local_python_module(svc_base, missing_pkg):
                                        logger.info(
                                            f"Skipping dependency auto-recovery [{row.id[:8]}]: '{missing_pkg}' matches a local module in {row.subdir}"
                                        )
                                        missing_pkg = None
                                    if missing_pkg:
                                        rel_manifest = _append_missing_dependency_to_manifest(
                                            safe_dir, row.subdir, rt_key, missing_pkg
                                        )
                                        dep_recovered = True
                                        recovery_attempts += 1
                                        if rel_manifest:
                                            logger.info(
                                                f"Auto-recovery {recovery_attempts}/2 [{row.id[:8]}]: added missing '{missing_pkg}' to {rel_manifest}"
                                            )
                                        if prep_cmd:
                                            prep_ok, _ = await self._run_prepare_step(
                                                workspace_id=ws.id,
                                                user_id=user_id,
                                                service_id=row.id,
                                                service_name=row.service_name,
                                                workspace_dir=safe_dir,
                                                subdir=row.subdir,
                                                image=row.image,
                                                profile=profile,
                                                prepare_command=str(prep_cmd),
                                                network_name=network_name,
                                                allow_inter_service_network=bool(allow_inter_service_network),
                                                allow_outbound_network=bool(allow_outbound_network),
                                                cpu_limit=cpu_limit,
                                                memory_limit=memory_limit,
                                                pids_limit=pids_limit,
                                                tmpfs_size=tmpfs_size,
                                                extra_env=safe_extra_env,
                                                cache_mount=cache_mount,
                                                owner_db=owner_db,
                                            )
                                            if prep_ok:
                                                attempts = max(attempts, attempt + 1)
                                                continue
                                        else:
                                            active_cmd = row.command
                                            attempts = max(attempts, attempt + 1)
                                            continue
                                if err_code == "invalid_dependency_version" and rt_key == "node":
                                    bad_pkg = _extract_invalid_npm_dependency(
                                        f"{err_msg or ''}\n{captured_logs or ''}"
                                    )
                                    if bad_pkg:
                                        rel_manifest = _remove_unused_invalid_npm_dependency(
                                            safe_dir, row.subdir, bad_pkg
                                        )
                                        if rel_manifest:
                                            recovery_attempts += 1
                                            logger.info(
                                                f"Auto-recovery {recovery_attempts}/2 [{row.id[:8]}]: removed unused invalid npm package '{bad_pkg}' from {rel_manifest}"
                                            )
                                            attempts = max(attempts, attempt + 1)
                                            continue
                                if err_code == "port_conflict" and host_port is not None:
                                    recovery_attempts += 1
                                    attempts = max(attempts, attempt + 1)
                                    continue
                            last_err = f"[{err_code or 'startup_failed'}] {err_msg or 'Service failed readiness check.'}"[:500]
                            break
                        row.container_name = container_name
                        row.network_name = network_name
                        row.host_port = host_port
                        row.status = "running"
                        row.health_status = health_st
                        row.error_message = None
                        row.started_at = _utcnow()
                        if safe_extra_env.get("VITE_API_PROXY_TARGET"):
                            cfg_meta = dict(row.config_json or {})
                            cfg_meta["resolved_proxy_target"] = safe_extra_env["VITE_API_PROXY_TARGET"]
                            row.config_json = cfg_meta
                        db.commit()
                        db.refresh(row)
                        logger.info(
                            f"Service started [{row.id[:8]}] ws={ws.id[:8]} "
                            f"net={network_name or 'none'} outbound={allow_outbound_network}"
                        )
                        stale_fe_ids = self._find_stale_frontend_siblings(db, row)
                        started_result = _serialize_service(row)
                        break

                    last_err = redact_secrets(stderr_b.decode("utf-8", errors="replace"))[:500]
                    await self.runner._force_remove_container(container_name)
                    if host_port is not None and _PORT_COLLISION_RE.search(last_err) and attempt < attempts:
                        logger.info(f"Loopback port {host_port} collision; retrying ({attempt}/{attempts})")
                        continue
                    break
                except (asyncio.TimeoutError, OSError) as exc:
                    logger.warning(f"Service start error [{row.id[:8]}]: {type(exc).__name__}")
                    await self.runner._force_remove_container(container_name)
                    last_err = f"Service container failed to start ({type(exc).__name__})."
                    break
                except Exception as exc:
                    logger.warning(f"Service start unexpected error [{row.id[:8]}]: {type(exc).__name__}")
                    await self.runner._force_remove_container(container_name)
                    last_err = "Isolated service container failed to start."
                    break

            if started_result is None:
                # Roll back newly created network on failure so zero orphan networks remain
                if created_network and network_name:
                    await self._remove_network_if_unused(network_name)
                row.status = "failed"
                row.health_status = "unhealthy"
                row.container_name = None
                row.network_name = None
                row.host_port = None
                row.error_message = last_err or "Service container failed to start."
                row.stopped_at = _utcnow()
                db.commit()
                db.refresh(row)
                logger.warning(
                    "[SERVICE] failed id=%s name=%s runtime=%s port=%s reason=%s",
                    row.id,
                    row.service_name,
                    row.runtime,
                    row.container_port or "-",
                    row.error_message,
                )
                return _serialize_service(row)

        # Outside workspace lock: if a backend just became ready while a frontend sibling
        # was already running without a matching VITE_API_PROXY_TARGET, restart that frontend
        # once so its Vite proxy picks up the live backend target.
        for fe_id in stale_fe_ids:
            try:
                logger.info(
                    "[SERVICE] resync_frontend fe=%s reason=missing_or_stale_proxy_target backend=%s",
                    fe_id[:8],
                    clean_name,
                )
                await self.restart_service(
                    db,
                    user_id=user_id,
                    workspace_id=ws.id,
                    service_id=fe_id,
                )
            except Exception as exc:
                logger.warning(
                    "[SERVICE] resync_frontend_failed fe=%s exc=%s",
                    fe_id[:8],
                    type(exc).__name__,
                )
        return started_result

    def _find_stale_frontend_siblings(
        self,
        db: Session,
        backend_row: WorkspaceServiceInstance,
    ) -> list[str]:
        """Returns IDs of running frontend siblings missing or having a stale VITE_API_PROXY_TARGET."""
        rt_low = (backend_row.runtime or "").lower()
        name_low = (backend_row.service_name or "").lower()
        is_be = (
            name_low in ("backend", "api", "server")
            or rt_low in ("python", "java", "go", "rust", "dotnet", "php")
        )
        if not is_be or not backend_row.container_port or not getattr(backend_row, "allow_inter_service_network", False):
            return []
        expected_target = f"http://{backend_row.service_name}:{int(backend_row.container_port)}"
        running_fes = (
            db.query(WorkspaceServiceInstance)
            .filter(
                WorkspaceServiceInstance.workspace_id == backend_row.workspace_id,
                WorkspaceServiceInstance.id != backend_row.id,
                WorkspaceServiceInstance.status == "running",
            )
            .all()
        )
        stale: list[str] = []
        for fe in running_fes:
            fe_name = (fe.service_name or "").lower()
            fe_rt = (fe.runtime or "").lower()
            if not ("front" in fe_name or "web" in fe_name or "ui" in fe_name or fe_rt == "node"):
                continue
            cfg_meta = fe.config_json or {}
            extra = cfg_meta.get("extra_env") or {}
            current_target = cfg_meta.get("resolved_proxy_target") or extra.get("VITE_API_PROXY_TARGET")
            if current_target != expected_target:
                stale.append(fe.id)
        return stale

    async def stop_service(self, db: Session, *, user_id: str, workspace_id: str, service_id: str) -> dict[str, Any]:
        async with _ws_lock(workspace_id):
            row = self._get_owned(db, user_id=user_id, workspace_id=workspace_id, service_id=service_id)
            net_name = row.network_name
            if row.container_name:
                removed = await self.runner._force_remove_container(row.container_name)
                if not removed:
                    row.cleanup_attempts = int(row.cleanup_attempts or 0) + 1
            row.status = "stopped"
            row.health_status = "stopped"
            row.stopped_at = _utcnow()
            logger.info("[SERVICE] stopped id=%s name=%s", row.id, row.service_name)
            db.commit()
            db.refresh(row)
            from app.sandbox.preview_manager import preview_manager
            preview_manager.revoke_service_sessions(row.id)
            if net_name:
                others = (
                    db.query(WorkspaceServiceInstance)
                    .filter(
                        WorkspaceServiceInstance.workspace_id == workspace_id,
                        WorkspaceServiceInstance.network_name == net_name,
                        WorkspaceServiceInstance.status.in_(("starting", "running")),
                    )
                    .count()
                )
                if others == 0:
                    await self._remove_network_if_unused(net_name)
            return _serialize_service(row)

    async def _recreate_approved_service(
        self,
        db: Session,
        *,
        row: WorkspaceServiceInstance,
        user_id: str,
        workspace_id: str,
    ) -> dict[str, Any]:
        if not row.approved_at:
            raise ValidationError("Service has never been approved; request approval to start it first.")
        _, profile = resolve_runtime_profile(row.runtime)
        cfg_json = row.config_json or {}
        cfg = get_settings()
        cpu_limit = _max_cpu_limit(cfg_json.get("cpu_limit"), cfg.SANDBOX_CPU_LIMIT)
        memory_limit = _max_memory_limit(
            cfg_json.get("memory_limit"),
            profile.get("memory_limit"),
            cfg.SANDBOX_MEMORY_LIMIT,
        )
        pids_limit = max(
            int(cfg_json.get("pids_limit") or cfg.SANDBOX_PIDS_LIMIT),
            int(profile.get("pids_limit") or 0),
        )
        tmpfs_size = str(cfg_json.get("tmpfs_size") or profile.get("tmpfs_size") or "128m")
        any_net = bool(row.allow_inter_service_network or row.allow_outbound_network)

        async with _ws_lock(workspace_id):
            ws_files_dir = self.ws_service.get_files_dir(user_id, workspace_id)
            safe_dir = self.runner.validate_workspace_path(user_id, ws_files_dir)
            owner_db = _db_owner_id(db)
            network_name: Optional[str] = None
            created_network = False
            if any_net:
                network_name = workspace_network_name(workspace_id, outbound=bool(row.allow_outbound_network))
                net_ok, created_network = await self._ensure_workspace_network(
                    network_name,
                    workspace_id=workspace_id,
                    outbound=bool(row.allow_outbound_network),
                    owner_db=owner_db,
                )
                if not net_ok:
                    row.status = "failed"
                    row.health_status = "unhealthy"
                    row.error_message = "Failed to recreate isolated workspace Docker network."
                    db.commit()
                    db.refresh(row)
                    return _serialize_service(row)

            tried_ports: set[int] = set()
            last_err = ""
            cache_mount, _ = self._ensure_workspace_runtime_cache(
                user_id, workspace_id, row.runtime, profile
            )
            active_restart_cmd = _ensure_missing_node_deps_install(
                _prefer_warm_npm_install(row.command, safe_dir, row.subdir),
                safe_dir,
                row.subdir,
            )
            recovery_attempts = 0
            max_recovery_attempts = 2
            attempts = MAX_PORT_BIND_RETRIES if (row.allow_loopback_preview and row.container_port) else 1
            attempt = 0
            while attempt < attempts:
                attempt += 1
                container_name = f"ascen-svc-{row.id[:12]}-{uuid.uuid4().hex[:6]}"
                host_port = (
                    _pick_free_loopback_port(tried_ports)
                    if (row.allow_loopback_preview and row.container_port)
                    else None
                )
                if host_port is not None:
                    tried_ports.add(host_port)
                row.status = "starting"
                row.container_name = container_name
                row.network_name = network_name
                row.host_port = host_port
                db.commit()
                restart_extra_env = _build_sibling_preview_env(
                    db,
                    workspace_id=workspace_id,
                    current_service_id=row.id,
                    current_service_name=row.service_name,
                    current_runtime=row.runtime,
                    base_env=filter_safe_env((row.config_json or {}).get("extra_env")),
                )
                args = self._build_service_docker_args(
                    container_name=container_name,
                    workspace_id=workspace_id,
                    user_id=user_id,
                    service_id=row.id,
                    service_name=row.service_name,
                    workspace_dir=safe_dir,
                    subdir=row.subdir,
                    image=row.image,
                    profile=profile,
                    command=active_restart_cmd,
                    allow_inter_service_network=bool(row.allow_inter_service_network),
                    allow_outbound_network=bool(row.allow_outbound_network),
                    allow_loopback_preview=bool(row.allow_loopback_preview),
                    network_name=network_name,
                    host_port=host_port,
                    container_port=row.container_port,
                    cpu_limit=cpu_limit,
                    memory_limit=memory_limit,
                    pids_limit=pids_limit,
                    tmpfs_size=tmpfs_size,
                    extra_env=restart_extra_env,
                    cache_mount=cache_mount,
                    owner_db=owner_db,
                )
                try:
                    async with get_docker_semaphore():
                        proc = await create_subprocess_compat(
                            *args,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                            env=minimal_docker_env(),
                        )
                        _, stderr_b = await run_process_bounded(proc, timeout_seconds=25)
                    if proc.returncode == 0:
                        ready, health_st, err_code, err_msg, captured_logs = await self._wait_for_service_readiness_with_logs(
                            container_name=container_name,
                            host_port=host_port,
                            timeout_seconds=_readiness_timeout_for_command(row.command),
                        )
                        if not ready:
                            if captured_logs:
                                cfg_meta = dict(row.config_json or {})
                                cfg_meta["last_logs"] = captured_logs[-6000:]
                                row.config_json = cfg_meta
                            await self.runner._force_remove_container(container_name)
                            if (
                                recovery_attempts < max_recovery_attempts
                                and err_code == "invalid_dependency_version"
                                and row.runtime == "node"
                            ):
                                bad_pkg = _extract_invalid_npm_dependency(
                                    f"{err_msg or ''}\n{captured_logs or ''}"
                                )
                                if bad_pkg:
                                    rel_manifest = _remove_unused_invalid_npm_dependency(
                                        safe_dir, row.subdir, bad_pkg
                                    )
                                    if rel_manifest:
                                        recovery_attempts += 1
                                        logger.info(
                                            f"Restart auto-recovery {recovery_attempts}/2 [{row.id[:8]}]: removed unused invalid npm package '{bad_pkg}' from {rel_manifest}"
                                        )
                                        attempts = max(attempts, attempt + 1)
                                        continue
                            last_err = f"[{err_code or 'startup_failed'}] {err_msg or 'Service failed readiness check.'}"[:500]
                            break
                        row.container_name = container_name
                        row.network_name = network_name
                        row.host_port = host_port
                        row.status = "running"
                        row.health_status = health_st
                        row.error_message = None
                        row.started_at = _utcnow()
                        row.stopped_at = None
                        if restart_extra_env.get("VITE_API_PROXY_TARGET"):
                            cfg_meta = dict(row.config_json or {})
                            cfg_meta["resolved_proxy_target"] = restart_extra_env["VITE_API_PROXY_TARGET"]
                            row.config_json = cfg_meta
                        db.commit()
                        db.refresh(row)
                        return _serialize_service(row)
                    last_err = redact_secrets(stderr_b.decode("utf-8", errors="replace"))[:500]
                    await self.runner._force_remove_container(container_name)
                    if host_port is not None and _PORT_COLLISION_RE.search(last_err) and attempt < attempts:
                        continue
                    break
                except (asyncio.TimeoutError, OSError) as exc:
                    await self.runner._force_remove_container(container_name)
                    last_err = f"Service container failed to restart ({type(exc).__name__})."
                    break

            if created_network and network_name:
                await self._remove_network_if_unused(network_name)
            row.status = "failed"
            row.health_status = "unhealthy"
            row.container_name = None
            row.network_name = None
            row.host_port = None
            row.error_message = last_err or "Service failed to restart."
            row.stopped_at = _utcnow()
            db.commit()
            db.refresh(row)
            return _serialize_service(row)

    async def restart_service(self, db: Session, *, user_id: str, workspace_id: str, service_id: str) -> dict[str, Any]:
        row = self._get_owned(db, user_id=user_id, workspace_id=workspace_id, service_id=service_id)
        if not row.container_name:
            if row.approved_at:
                return await self._recreate_approved_service(
                    db, row=row, user_id=user_id, workspace_id=workspace_id
                )
            raise ValidationError("Service has never been started; request approval to start it first.")
        docker_bin = resolve_docker_binary()
        if not docker_bin:
            row.status = "sandbox_unavailable"
            db.commit()
            return _serialize_service(row)
        if row.status == "stopped":
            return await self._recreate_approved_service(
                db, row=row, user_id=user_id, workspace_id=workspace_id
            )
        restarted_ok = False
        needs_recreate = False
        async with get_docker_semaphore():
            try:
                proc = await create_subprocess_compat(
                    docker_bin, "restart", "-t", "5", row.container_name,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                    env=minimal_docker_env(),
                )
                _, stderr_b = await run_process_bounded(proc, timeout_seconds=20)
                if proc.returncode == 0:
                    restarted_ok = True
                else:
                    err_txt = redact_secrets(stderr_b.decode("utf-8", errors="replace"))[:500]
                    if "no such container" in err_txt.lower():
                        needs_recreate = True
                    else:
                        row.status = "failed"
                        row.health_status = "unhealthy"
                        row.error_message = err_txt
            except asyncio.TimeoutError:
                row.status = "failed"
                row.health_status = "unhealthy"
                row.error_message = "Service restart timed out."
            except OSError as exc:
                row.status = "error"
                row.error_message = f"Could not execute Docker CLI ({type(exc).__name__})."
        if needs_recreate:
            return await self._recreate_approved_service(
                db, row=row, user_id=user_id, workspace_id=workspace_id
            )
        if restarted_ok:
            ready, health_st, err_code, err_msg = await self._wait_for_service_readiness(
                container_name=row.container_name,
                host_port=row.host_port,
                timeout_seconds=_readiness_timeout_for_command(row.command),
            )
            if ready:
                row.status = "running"
                row.health_status = health_st
                row.error_message = None
                row.started_at = _utcnow()
            else:
                row.status = "failed"
                row.health_status = health_st
                row.error_message = f"[{err_code or 'startup_failed'}] {err_msg or 'Service failed readiness check.'}"[:500]
                from app.sandbox.preview_manager import preview_manager
                preview_manager.revoke_service_sessions(row.id)
        db.commit()
        db.refresh(row)
        return _serialize_service(row)

    async def get_logs(
        self,
        db: Session,
        *,
        user_id: str,
        workspace_id: str,
        service_id: str,
        tail: int = 150,
        since: Optional[str] = None,
    ) -> dict[str, Any]:
        row = self._get_owned(db, user_id=user_id, workspace_id=workspace_id, service_id=service_id)
        saved_logs = str((row.config_json or {}).get("last_logs") or "")
        if not row.container_name:
            return {"id": row.id, "status": row.status, "logs": "" if since else redact_secrets(saved_logs)}
        docker_bin = resolve_docker_binary()
        if not docker_bin:
            return {"id": row.id, "status": "sandbox_unavailable", "logs": "" if since else redact_secrets(saved_logs)}
        cmd_args = [docker_bin, "logs", "--tail", str(max(10, min(int(tail), 500)))]
        if since:
            cmd_args.extend(["--since", str(since)])
        cmd_args.append(row.container_name)
        async with get_docker_semaphore():
            try:
                proc = await create_subprocess_compat(
                    *cmd_args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env=minimal_docker_env(),
                )
                out_b, _ = await run_process_bounded(proc, timeout_seconds=8)
                live_logs = redact_secrets(out_b.decode("utf-8", errors="replace"))
                if not since and not live_logs.strip() and saved_logs:
                    live_logs = redact_secrets(saved_logs)
                return {
                    "id": row.id,
                    "status": row.status,
                    "logs": live_logs,
                }
            except asyncio.TimeoutError:
                return {"id": row.id, "status": row.status, "logs": redact_secrets(saved_logs), "error_message": "Log fetch timed out."}
            except OSError as exc:
                return {"id": row.id, "status": "error", "logs": redact_secrets(saved_logs), "error_message": f"Docker CLI error ({type(exc).__name__})."}

    async def _wait_for_service_readiness(
        self,
        *,
        container_name: str,
        host_port: Optional[int],
        timeout_seconds: float = 10.0,
    ) -> tuple[bool, str, Optional[str], Optional[str]]:
        ready, health_st, err_code, err_msg, _logs = await self._wait_for_service_readiness_with_logs(
            container_name=container_name,
            host_port=host_port,
            timeout_seconds=timeout_seconds,
        )
        return ready, health_st, err_code, err_msg

    async def _wait_for_service_readiness_with_logs(
        self,
        *,
        container_name: str,
        host_port: Optional[int],
        timeout_seconds: float = 10.0,
    ) -> tuple[bool, str, Optional[str], Optional[str], str]:
        """Verifies container is actually running (not crashed/OOMKilled) and TCP port is listening if bound."""
        docker_bin = resolve_docker_binary()
        if not docker_bin:
            return False, "unknown", "missing_runtime", "Docker binary unavailable.", ""
        deadline = asyncio.get_event_loop().time() + max(1.0, float(timeout_seconds))
        last_state = ""
        missing_attempts = 0
        while True:
            async with get_docker_semaphore():
                try:
                    proc = await create_subprocess_compat(
                        docker_bin, "inspect", "--format",
                        "{{.State.Status}}|{{.State.ExitCode}}|{{.State.OOMKilled}}",
                        container_name,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        env=minimal_docker_env(),
                    )
                    out_b, err_b = await run_process_bounded(proc, timeout_seconds=5)
                    raw = out_b.decode("utf-8", errors="replace").strip()
                    if proc.returncode != 0 or not raw:
                        missing_attempts += 1
                        if missing_attempts < 3:
                            await asyncio.sleep(0.25)
                            continue
                        err_detail = redact_secrets(err_b.decode("utf-8", errors="replace")).strip()
                        msg = f"Container '{container_name}' is no longer present."
                        if err_detail:
                            msg = f"{msg} {err_detail[:220]}"
                        return False, "unhealthy", "container_missing", msg, ""
                    missing_attempts = 0
                except (asyncio.TimeoutError, OSError):
                    return False, "timeout", "health_check_timeout", "Container inspect timed out during readiness check.", ""

            parts = raw.split("|")
            state = parts[0].strip().lower() if parts else ""
            exit_code = parts[1].strip() if len(parts) > 1 else ""
            oom = (parts[2].strip().lower() == "true") if len(parts) > 2 else False
            last_state = state

            if oom:
                diag = diagnose_container_failure("", exit_code=exit_code, oom_killed=True)
                return False, "unhealthy", "resource_limit_exceeded", f"{diag['summary']} {diag['recommended_action']}"[:480], ""
            if state in ("exited", "dead"):
                logs_tail = await self._fetch_container_logs_tail(docker_bin, container_name)
                diag = diagnose_container_failure(logs_tail, exit_code=exit_code, oom_killed=False)
                detail = f"{diag['summary']} {diag['recommended_action']}"
                return False, "unhealthy", diag["category"], detail[:480], logs_tail

            if state == "running":
                if host_port is None:
                    return True, "healthy", None, None, ""
                if await asyncio.to_thread(_check_tcp_port, "127.0.0.1", host_port):
                    remaining = max(1.0, deadline - asyncio.get_event_loop().time())
                    if await _check_http_ready("127.0.0.1", host_port, timeout=min(15.0, remaining)):
                        return True, "healthy", None, None, ""

            if asyncio.get_event_loop().time() >= deadline:
                logs_tail = await self._fetch_container_logs_tail(docker_bin, container_name)
                msg = f"Readiness check timed out (state={last_state or 'unknown'})."
                if host_port is not None:
                    msg = f"Port {host_port} did not become ready within {timeout_seconds:.0f}s."
                if logs_tail:
                    msg = f"{msg} Logs: {logs_tail[-300:]}"
                return False, "timeout", "health_check_timeout", msg[:480], logs_tail
            await asyncio.sleep(0.25)

    async def _fetch_container_logs_tail(self, docker_bin: str, container_name: str) -> str:
        async with get_docker_semaphore():
            try:
                proc = await create_subprocess_compat(
                    docker_bin, "logs", "--tail", "150", container_name,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env=minimal_docker_env(),
                )
                out_b, _ = await run_process_bounded(proc, timeout_seconds=4)
                return redact_secrets(out_b.decode("utf-8", errors="replace")).strip()[-6000:]
            except Exception:
                return ""

    async def check_health(self, db: Session, *, user_id: str, workspace_id: str, service_id: str) -> dict[str, Any]:
        row = self._get_owned(db, user_id=user_id, workspace_id=workspace_id, service_id=service_id)
        if not row.container_name:
            return _serialize_service(row)
        docker_bin = resolve_docker_binary()
        if not docker_bin:
            return {"id": row.id, "status": "sandbox_unavailable", "health_status": "unknown"}
        async with get_docker_semaphore():
            try:
                proc = await create_subprocess_compat(
                    docker_bin, "inspect", "--format", "{{.State.Status}}", row.container_name,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=minimal_docker_env(),
                )
                out_b, _ = await run_process_bounded(proc, timeout_seconds=8)
                state = out_b.decode("utf-8", errors="replace").strip().lower()
                if proc.returncode != 0 or not state:
                    row.status = "stopped"
                    row.health_status = "stopped"
                elif state == "running":
                    row.status = "running"
                    if row.allow_loopback_preview and row.host_port:
                        http_ok = await _check_http_ready("127.0.0.1", row.host_port)
                        row.health_status = "healthy" if http_ok else "starting"
                    else:
                        row.health_status = "healthy"
                else:
                    row.status = "failed" if state in ("exited", "dead") else state
                    row.health_status = "unhealthy"
                    if state in ("exited", "dead") and not row.error_message:
                        logs_tail = await self._fetch_container_logs_tail(docker_bin, row.container_name)
                        diag = diagnose_container_failure(logs_tail)
                        row.error_message = f"[{diag['category']}] {diag['summary']}"[:480]
            except asyncio.TimeoutError:
                row.health_status = "timeout"
                row.error_message = "Health check timed out."
            except OSError as exc:
                row.health_status = "unknown"
                row.error_message = f"Docker CLI error ({type(exc).__name__})."
        db.commit()
        db.refresh(row)
        return _serialize_service(row)

    async def cleanup_workspace_services(self, db: Session, workspace_id: str) -> dict[str, Any]:
        """Stops/removes all containers & workspace-scoped networks before workspace deletion."""
        from app.sandbox.preview_manager import preview_manager
        preview_manager.revoke_workspace_sessions(workspace_id)
        removed_containers = 0
        failed_containers: list[str] = []
        networks_to_remove: set[str] = {
            workspace_network_name(workspace_id, outbound=False),
            workspace_network_name(workspace_id, outbound=True),
        }
        async with _ws_lock(workspace_id):
            rows = (
                db.query(WorkspaceServiceInstance)
                .filter(WorkspaceServiceInstance.workspace_id == workspace_id)
                .all()
            )
            for row in rows:
                if row.network_name:
                    networks_to_remove.add(row.network_name)
                if row.container_name and row.status in ("starting", "running", "failed", "error"):
                    ok = await self.runner._force_remove_container(row.container_name)
                    if ok:
                        removed_containers += 1
                    else:
                        failed_containers.append(row.container_name)
                        row.cleanup_attempts = int(row.cleanup_attempts or 0) + 1
                row.status = "stopped"
                row.health_status = "stopped"
                row.stopped_at = _utcnow()
            db.commit()

            # Remove any workspace-scoped networks owned by ASCEN
            for net in sorted(networks_to_remove):
                await self._remove_network_if_unused(net)

        logger.info(
            f"Workspace cleanup ws={workspace_id[:8]} removed={removed_containers} failed={len(failed_containers)}"
        )
        return {"removed_containers": removed_containers, "failed_containers": failed_containers}

    async def reconcile_on_startup(self, db: Session) -> dict[str, Any]:
        """Reconciles persisted DB service rows and removes orphaned ASCEN-labeled resources ONLY."""
        avail = await self.runner.detect_availability_async()
        reconciled = 0
        orphaned_containers = 0
        orphaned_networks = 0

        owner_db = _db_owner_id(db)
        now = _utcnow()
        active_rows = (
            db.query(WorkspaceServiceInstance)
            .filter(WorkspaceServiceInstance.status.in_(("starting", "running")))
            .all()
        )
        valid_container_names: set[str] = set()
        valid_service_ids: set[str] = set()
        valid_network_names: set[str] = set()
        docker_bin = resolve_docker_binary() if avail.get("available") else None

        for row in active_rows:
            if row.status == "starting":
                approved_utc = _as_utc(row.approved_at) or _as_utc(row.created_at)
                if approved_utc is not None and (now - approved_utc) <= timedelta(seconds=RECONCILE_STARTING_GRACE_SECONDS):
                    valid_service_ids.add(row.id)
                    if row.container_name:
                        valid_container_names.add(row.container_name)
                    if row.network_name:
                        valid_network_names.add(row.network_name)
                    continue
            if not docker_bin or not row.container_name:
                row.status = "stopped"
                row.health_status = "stopped"
                row.stopped_at = now
                reconciled += 1
                continue
            try:
                proc = await create_subprocess_compat(
                    docker_bin, "inspect", "--format", "{{.State.Status}}", row.container_name,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=minimal_docker_env(),
                )
                out_b, _ = await run_process_bounded(proc, timeout_seconds=8)
                state = out_b.decode("utf-8", errors="replace").strip().lower()
                if proc.returncode == 0 and state == "running":
                    valid_container_names.add(row.container_name)
                    valid_service_ids.add(row.id)
                    if row.network_name:
                        valid_network_names.add(row.network_name)
                    if row.allow_loopback_preview and row.host_port:
                        http_ok = await _check_http_ready("127.0.0.1", row.host_port)
                        row.health_status = "healthy" if http_ok else "starting"
                    else:
                        row.health_status = "healthy"
                else:
                    row.status = "stopped"
                    row.health_status = "stopped"
                    row.stopped_at = now
                    reconciled += 1
            except (asyncio.TimeoutError, OSError):
                row.status = "stopped"
                row.health_status = "unknown"
                reconciled += 1
        # Mark stale awaiting_approval pull records as cancelled after restart
        db.query(RuntimePullApproval).filter(RuntimePullApproval.status == "pulling").update(
            {"status": "failed", "error_message": "Interrupted by backend restart.", "completed_at": now},
            synchronize_session=False,
        )
        db.commit()

        # Remove ONLY orphaned containers/networks carrying ascen.managed=true owned by THIS DB
        # Uses asyncio.to_thread(subprocess.run) so startup works under Windows SelectorEventLoop (--reload) too.
        if docker_bin:
            try:
                ps_res = await asyncio.to_thread(
                    subprocess.run,
                    [
                        docker_bin, "ps", "-a",
                        "--filter", "label=ascen.managed=true",
                        "--format", '{{.Names}}|{{.Label "ascen.service_id"}}|{{.Label "ascen.owner_db"}}',
                    ],
                    capture_output=True,
                    timeout=8,
                    check=False,
                    env=minimal_docker_env(),
                )
                for line in (ps_res.stdout or b"").decode("utf-8", errors="replace").splitlines():
                    raw = line.strip()
                    if not raw:
                        continue
                    parts = raw.split("|")
                    cname = parts[0].strip() if len(parts) > 0 else ""
                    svc_id = parts[1].strip() if len(parts) > 1 else ""
                    c_owner = parts[2].strip() if len(parts) > 2 else ""
                    if not cname:
                        continue
                    # Never reap containers owned by a different database/instance
                    if c_owner and c_owner != owner_db:
                        continue
                    # Never reap containers belonging to an active or in-flight starting service
                    if cname in valid_container_names or (svc_id and svc_id in valid_service_ids):
                        continue
                    if await self.runner._force_remove_container(cname):
                        orphaned_containers += 1
            except (asyncio.TimeoutError, subprocess.TimeoutExpired, NotImplementedError, OSError):
                pass

            try:
                ns_res = await asyncio.to_thread(
                    subprocess.run,
                    [
                        docker_bin, "network", "ls",
                        "--filter", "label=ascen.managed=true",
                        "--format", '{{.Name}}|{{.Label "ascen.owner_db"}}',
                    ],
                    capture_output=True,
                    timeout=8,
                    check=False,
                    env=minimal_docker_env(),
                )
                for line in (ns_res.stdout or b"").decode("utf-8", errors="replace").splitlines():
                    raw = line.strip()
                    if not raw:
                        continue
                    parts = raw.split("|")
                    nname = parts[0].strip() if len(parts) > 0 else ""
                    n_owner = parts[1].strip() if len(parts) > 1 else ""
                    if not nname:
                        continue
                    # Never remove networks owned by a different database/instance
                    if n_owner and n_owner != owner_db:
                        continue
                    if nname not in valid_network_names:
                        if await self._remove_network_if_unused(nname):
                            orphaned_networks += 1
            except (asyncio.TimeoutError, subprocess.TimeoutExpired, NotImplementedError, OSError):
                pass

        logger.info(
            f"Startup reconciliation: stale_rows={reconciled} "
            f"orphaned_containers={orphaned_containers} orphaned_networks={orphaned_networks}"
        )
        return {
            "reconciled": reconciled,
            "orphaned_containers": orphaned_containers,
            "orphaned_networks": orphaned_networks,
        }

    async def shutdown_cleanup(self, db: Session) -> dict[str, Any]:
        """Gracefully stops ASCEN-managed running service containers on backend shutdown."""
        rows = (
            db.query(WorkspaceServiceInstance)
            .filter(WorkspaceServiceInstance.status.in_(("starting", "running")))
            .all()
        )
        ws_ids = sorted({r.workspace_id for r in rows})
        total_removed = 0
        for ws_id in ws_ids:
            try:
                res = await self.cleanup_workspace_services(db, ws_id)
                total_removed += int(res.get("removed_containers", 0))
            except Exception as exc:
                logger.warning(f"Shutdown cleanup failed for ws={ws_id[:8]}: {type(exc).__name__}")
        return {"workspaces_cleaned": len(ws_ids), "removed_containers": total_removed}


service_manager = WorkspaceServiceManager()

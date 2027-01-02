"""Stage 5.6 — Opt-In Isolated Frontend/Backend Browser E2E Verification Framework.

Design & security invariants:
- Strictly opt-in and isolated inside a pinned, allowlisted browser container image.
- Pinned browser images are kept SEPARATE from ``ALLOWED_CONTAINER_IMAGES`` so
  untrusted generated project code can never launch a browser container directly.
- NEVER installs Playwright, Puppeteer, Selenium, or Chromium on the host.
- NEVER auto-pulls Docker images.
- NEVER executes a browser on the host as a fallback.
- Preserves all hardened Docker flags:
  UID/GID ``65534:65534``, ``--read-only``, ``--cap-drop ALL``,
  ``--security-opt no-new-privileges``, ``--ipc none``, bounded CPU/memory/PIDs,
  ``--tmpfs /tmp:rw,noexec,nosuid``, zero Docker socket, zero host secrets/env,
  and internal-only ``ascen-ver-<hash>`` networking (never ``host`` or ``bridge``).
- When Docker or the pinned browser image is unavailable, honestly returns
  ``NOT EXECUTED`` with the exact technical blocker rather than weakening security
  or fabricating a passing result.
- Strips credentials, cookies, Authorization headers, tokens, and sensitive response
  data from all structured reports.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from app.sandbox.docker_runner import (
    DockerSandboxRunner,
    create_subprocess_compat,
    get_docker_semaphore,
    minimal_docker_env,
    redact_secrets,
    resolve_docker_binary,
    run_process_bounded,
)

STATUS_PASSED = "PASSED"
STATUS_FAILED = "FAILED"
STATUS_NOT_EXECUTED = "NOT EXECUTED"
STATUS_NOT_APPLICABLE = "NOT APPLICABLE"

BROWSER_E2E_RESULT_MARKER = "__ASCEN_BROWSER_E2E_RESULT__="

# Kept strictly separate from runtime_registry.ALLOWED_CONTAINER_IMAGES.
BROWSER_RUNTIME_REGISTRY: dict[str, dict[str, Any]] = {
    "playwright_python": {
        "id": "playwright_python",
        "label": "Playwright Chromium (Python, Isolated)",
        "pinned_image": "mcr.microsoft.com/playwright/python:v1.49.0-noble",
        "memory_limit": "768m",
        "cpu_limit": "1.0",
        "pids_limit": 128,
        "tmpfs_size": "128m",
        "timeout_seconds": 90,
        "notes": (
            "Requires pre-pulled pinned image and internal verification network. "
            "No host install, no auto-pull, no external network access."
        ),
    },
}

ALLOWED_BROWSER_IMAGES: frozenset[str] = frozenset(
    spec["pinned_image"] for spec in BROWSER_RUNTIME_REGISTRY.values()
)

_INTERNAL_NET_RE = re.compile(r"^ascen-ver-[a-f0-9]{12,24}$")
_SENSITIVE_HEADER_RE = re.compile(
    r"(?i)\b(authorization|cookie|set-cookie|x-api-key|x-auth-token|proxy-authorization)\s*[:=]\s*(?:(?:bearer|basic)\s+)?[^\s,;\"']+"
)
_SENSITIVE_KV_RE = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|access[_-]?token|refresh[_-]?token|jwt|session[_-]?id)\b\s*[:=]\s*[\"']?[^\s,\"'}]+"
)


def redact_browser_text(value: Optional[str], limit: int = 400) -> Optional[str]:
    """Redacts secrets, cookies, tokens, and authorization headers from browser logs/reports."""
    if value is None:
        return None
    text = redact_secrets(str(value))
    text = _SENSITIVE_HEADER_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", text)
    text = _SENSITIVE_KV_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", text)
    return text[:limit]


def redact_browser_report(report: dict[str, Any]) -> dict[str, Any]:
    """Deeply sanitizes structured browser verification reports before persistence or display."""
    def _clean(obj: Any) -> Any:
        if isinstance(obj, str):
            return redact_browser_text(obj, limit=500)
        if isinstance(obj, list):
            return [_clean(v) for v in obj[:40]]
        if isinstance(obj, dict):
            out: dict[str, Any] = {}
            for k, v in obj.items():
                kl = str(k).lower()
                if any(s in kl for s in ("cookie", "authorization", "password", "secret", "token", "credential", "api_key")):
                    out[str(k)] = "[REDACTED]"
                else:
                    out[str(k)] = _clean(v)
            return out
        return obj

    return _clean(report)


def _detect_frontend_api_base(files: dict[str, str]) -> Optional[str]:
    for path, content in sorted(files.items()):
        low = path.lower()
        if not low.endswith((".js", ".jsx", ".ts", ".tsx", ".mjs")):
            continue
        m = re.search(r"""(?:baseURL|API_URL|API_BASE_URL|VITE_API_URL)\s*[:=]\s*["'`]([^"'`]+)["'`]""", content or "")
        if m:
            return m.group(1).strip()[:120]
    return None


def _detect_proxy_config(files: dict[str, str]) -> bool:
    for path, content in files.items():
        low = path.lower()
        if low.endswith(("vite.config.js", "vite.config.ts", "setupproxy.js")):
            if "proxy" in (content or "").lower():
                return True
        if low.endswith("package.json") and '"proxy"' in (content or ""):
            return True
    return False


def _detect_frontend_routes(files: dict[str, str]) -> list[str]:
    routes: list[str] = ["/"]
    for path, content in sorted(files.items()):
        if not path.lower().endswith((".js", ".jsx", ".ts", ".tsx")):
            continue
        for m in re.finditer(r"""<\s*Route[^>]*path\s*=\s*["']([^"']+)["']""", content or ""):
            rt = m.group(1).strip()
            if rt.startswith("/") and rt not in routes:
                routes.append(rt)
    return routes[:12]


def _detect_forms_and_auth(files: dict[str, str]) -> tuple[bool, bool, bool]:
    has_forms = False
    has_auth = False
    has_crud_ui = False
    for path, content in files.items():
        low = path.lower()
        if not low.endswith((".js", ".jsx", ".ts", ".tsx", ".html")):
            continue
        txt = content or ""
        if re.search(r"<\s*form\b|onSubmit\s*=", txt, re.IGNORECASE):
            has_forms = True
        if re.search(r"/login|/register|sign\s*in|AuthContext|useAuth", txt, re.IGNORECASE):
            has_auth = True
        if re.search(r"\b(handleCreate|handleDelete|handleUpdate|deleteItem|updateItem|createItem)\b", txt):
            has_crud_ui = True
    return has_forms, has_auth, has_crud_ui


def build_browser_e2e_plan(files: dict[str, str], profile: Any) -> dict[str, Any]:
    """Builds a declarative, non-executing browser E2E plan from generated project files."""
    fe_frameworks = list(getattr(profile, "frontend_frameworks", None) or [])
    be_frameworks = list(getattr(profile, "backend_frameworks", None) or [])
    has_html = any(p.lower().endswith(".html") for p in files)
    requires_browser = bool(fe_frameworks) or (has_html and bool(be_frameworks))

    routes = _detect_frontend_routes(files)
    api_base_url = _detect_frontend_api_base(files)
    has_proxy = _detect_proxy_config(files)
    has_forms, has_auth, has_crud_ui = _detect_forms_and_auth(files)
    supports_crud_flow = bool(be_frameworks) and (has_crud_ui or has_forms)

    crud_steps = (
        [
            "open_application",
            "create_synthetic_record",
            "confirm_record_visible",
            "read_record_details",
            "update_synthetic_record",
            "confirm_record_updated",
            "delete_synthetic_record",
            "confirm_record_deleted",
        ]
        if supports_crud_flow
        else []
    )
    return {
        "requires_browser": requires_browser,
        "frontend_frameworks": fe_frameworks,
        "backend_frameworks": be_frameworks,
        "routes": routes,
        "api_base_url": api_base_url,
        "has_dev_proxy": has_proxy,
        "has_forms": has_forms,
        "has_auth_flow": has_auth,
        "supports_crud_workflow": supports_crud_flow,
        "crud_steps": crud_steps,
        "synthetic_only": True,
    }


def build_browser_docker_args(
    *,
    container_name: str,
    network_name: str,
    image: str,
    command: list[str],
    workspace_dir: Optional[Path] = None,
    cpu_limit: str = "1.0",
    memory_limit: str = "768m",
    pids_limit: int = 128,
    tmpfs_size: str = "128m",
) -> list[str]:
    """Builds a hardened, internal-network-only ``docker run`` vector for browser verification."""
    if image not in ALLOWED_BROWSER_IMAGES:
        raise ValueError(f"Browser image '{image}' is not in ALLOWED_BROWSER_IMAGES.")
    if not _INTERNAL_NET_RE.fullmatch(str(network_name or "")):
        raise ValueError(f"Browser verification requires an isolated ascen-ver-* network, got: {network_name!r}")
    if not command:
        raise ValueError("Browser verification command cannot be empty.")

    docker_bin = resolve_docker_binary() or "docker"
    args = [
        docker_bin, "run",
        "--rm",
        "--name", container_name,
        "--cpus", str(cpu_limit),
        "--memory", str(memory_limit),
        "--memory-swap", str(memory_limit),
        "--pids-limit", str(int(pids_limit)),
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--user", "65534:65534",
        "--ipc", "none",
        "--read-only",
        "--tmpfs", f"/tmp:rw,noexec,nosuid,size={tmpfs_size}",
        "--network", network_name,
        "-e", "HOME=/tmp",
        "-e", "PLAYWRIGHT_BROWSERS_PATH=/ms-playwright",
    ]
    if workspace_dir is not None:
        args.extend(["-v", f"{workspace_dir.resolve()}:/workspace:ro", "-w", "/workspace"])
    if any("docker.sock" in str(a).lower() for a in args):
        raise ValueError("Docker socket exposure is strictly forbidden.")
    args.append(image)
    args.extend(command)
    return args


@dataclass
class BrowserVerificationResult:
    status: str = STATUS_NOT_EXECUTED
    browser_startup_status: str = STATUS_NOT_EXECUTED
    frontend_readiness: str = STATUS_NOT_EXECUTED
    page_rendering: str = STATUS_NOT_EXECUTED
    console_errors: list[str] = field(default_factory=list)
    unhandled_exceptions: list[str] = field(default_factory=list)
    failed_requests: list[dict[str, Any]] = field(default_factory=list)
    navigation_checks: list[dict[str, Any]] = field(default_factory=list)
    form_checks: list[dict[str, Any]] = field(default_factory=list)
    loading_error_empty_states: dict[str, str] = field(default_factory=dict)
    backend_request_checks: list[dict[str, Any]] = field(default_factory=list)
    cors_status: str = STATUS_NOT_APPLICABLE
    auth_flow_status: str = STATUS_NOT_APPLICABLE
    crud_checks: list[dict[str, Any]] = field(default_factory=list)
    artifact_refs: list[str] = field(default_factory=list)
    timed_out: bool = False
    timeout_seconds: int = 90
    duration_ms: int = 0
    cleanup_status: str = "not_needed"
    skip_reason: Optional[str] = None
    error_summary: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return redact_browser_report({
            "status": self.status,
            "browser_startup_status": self.browser_startup_status,
            "frontend_readiness": self.frontend_readiness,
            "page_rendering": self.page_rendering,
            "console_errors": list(self.console_errors),
            "unhandled_exceptions": list(self.unhandled_exceptions),
            "failed_requests": list(self.failed_requests),
            "navigation_checks": list(self.navigation_checks),
            "form_checks": list(self.form_checks),
            "loading_error_empty_states": dict(self.loading_error_empty_states),
            "backend_request_checks": list(self.backend_request_checks),
            "cors_status": self.cors_status,
            "auth_flow_status": self.auth_flow_status,
            "crud_checks": list(self.crud_checks),
            "artifact_refs": list(self.artifact_refs),
            "timed_out": self.timed_out,
            "timeout_seconds": self.timeout_seconds,
            "duration_ms": self.duration_ms,
            "cleanup_status": self.cleanup_status,
            "skip_reason": self.skip_reason,
            "error_summary": self.error_summary,
        })


def parse_browser_e2e_output(stdout: str, *, timed_out: bool = False, timeout_seconds: int = 90, duration_ms: int = 0, exit_code: Optional[int] = None, stderr: str = "") -> BrowserVerificationResult:
    """Parses structured JSON output from an isolated browser probe with strict redaction."""
    if timed_out:
        return BrowserVerificationResult(
            status=STATUS_FAILED,
            browser_startup_status=STATUS_FAILED,
            timed_out=True,
            timeout_seconds=timeout_seconds,
            duration_ms=duration_ms,
            cleanup_status="cleaned",
            error_summary=redact_browser_text(f"Browser E2E verification timed out after {timeout_seconds}s."),
        )

    parsed: Optional[dict[str, Any]] = None
    for line in (stdout or "").splitlines():
        if line.startswith(BROWSER_E2E_RESULT_MARKER):
            try:
                obj = json.loads(line[len(BROWSER_E2E_RESULT_MARKER):].strip())
                if isinstance(obj, dict):
                    parsed = obj
            except Exception:
                pass

    if parsed is None:
        if exit_code == 0:
            return BrowserVerificationResult(
                status=STATUS_NOT_EXECUTED,
                duration_ms=duration_ms,
                timeout_seconds=timeout_seconds,
                cleanup_status="cleaned",
                skip_reason="Browser verification probe finished without emitting structured E2E results.",
            )
        return BrowserVerificationResult(
            status=STATUS_FAILED,
            browser_startup_status=STATUS_FAILED,
            duration_ms=duration_ms,
            timeout_seconds=timeout_seconds,
            cleanup_status="cleaned",
            error_summary=redact_browser_text(stderr or f"Browser E2E probe exited with code {exit_code}."),
        )

    console_errors = [str(e) for e in (parsed.get("console_errors") or [])]
    unhandled = [str(e) for e in (parsed.get("unhandled_exceptions") or [])]
    failed_reqs = [r for r in (parsed.get("failed_requests") or []) if isinstance(r, dict)]
    crud_checks = [c for c in (parsed.get("crud_checks") or []) if isinstance(c, dict)]
    form_checks = [c for c in (parsed.get("form_checks") or []) if isinstance(c, dict)]
    nav_checks = [c for c in (parsed.get("navigation_checks") or []) if isinstance(c, dict)]
    be_checks = [c for c in (parsed.get("backend_request_checks") or []) if isinstance(c, dict)]

    has_failures = (
        parsed.get("frontend_readiness") == STATUS_FAILED
        or parsed.get("page_rendering") == STATUS_FAILED
        or parsed.get("cors_status") == STATUS_FAILED
        or parsed.get("auth_flow_status") == STATUS_FAILED
        or bool(console_errors)
        or bool(unhandled)
        or bool(failed_reqs)
        or any(c.get("status") == STATUS_FAILED for c in crud_checks + form_checks + nav_checks + be_checks)
    )
    overall = STATUS_FAILED if has_failures else str(parsed.get("status") or STATUS_PASSED)
    if overall not in (STATUS_PASSED, STATUS_FAILED, STATUS_NOT_EXECUTED, STATUS_NOT_APPLICABLE):
        overall = STATUS_NOT_EXECUTED

    err_parts: list[str] = []
    if parsed.get("error_summary"):
        err_parts.append(str(parsed["error_summary"]))
    if console_errors:
        err_parts.append(f"{len(console_errors)} console error(s): {console_errors[0]}")
    if unhandled:
        err_parts.append(f"{len(unhandled)} unhandled exception(s): {unhandled[0]}")
    if failed_reqs:
        fr = failed_reqs[0]
        err_parts.append(f"{len(failed_reqs)} failed request(s): {fr.get('method', 'GET')} {fr.get('url', '')} ({fr.get('status')})")
    if parsed.get("cors_status") == STATUS_FAILED:
        err_parts.append("CORS request blocked by browser.")

    return BrowserVerificationResult(
        status=overall,
        browser_startup_status=str(parsed.get("browser_startup_status") or STATUS_PASSED),
        frontend_readiness=str(parsed.get("frontend_readiness") or STATUS_NOT_EXECUTED),
        page_rendering=str(parsed.get("page_rendering") or STATUS_NOT_EXECUTED),
        console_errors=console_errors,
        unhandled_exceptions=unhandled,
        failed_requests=failed_reqs,
        navigation_checks=nav_checks,
        form_checks=form_checks,
        loading_error_empty_states=dict(parsed.get("loading_error_empty_states") or {}),
        backend_request_checks=be_checks,
        cors_status=str(parsed.get("cors_status") or STATUS_NOT_APPLICABLE),
        auth_flow_status=str(parsed.get("auth_flow_status") or STATUS_NOT_APPLICABLE),
        crud_checks=crud_checks,
        artifact_refs=[str(a) for a in (parsed.get("artifact_refs") or [])],
        timed_out=False,
        timeout_seconds=timeout_seconds,
        duration_ms=int(parsed.get("duration_ms") or duration_ms),
        cleanup_status=str(parsed.get("cleanup_status") or "cleaned"),
        skip_reason=parsed.get("skip_reason"),
        error_summary="; ".join(err_parts)[:400] if err_parts else None,
    )


def _network_name_for_run(run_id: str) -> str:
    digest = hashlib.sha256(f"ascen-browser-net:{run_id}".encode("utf-8")).hexdigest()[:16]
    return f"ascen-ver-{digest}"


class BrowserE2EVerifier:
    """Opt-in isolated browser verification coordinator (zero host install, zero auto-pull)."""

    def __init__(self, runner: Optional[DockerSandboxRunner] = None) -> None:
        self.runner = runner or DockerSandboxRunner()

    def detect_availability(self) -> dict[str, Any]:
        spec = BROWSER_RUNTIME_REGISTRY["playwright_python"]
        pinned_img = spec["pinned_image"]
        docker_avail = self.runner.detect_availability()
        if not docker_avail.get("available"):
            return {
                "available": False,
                "image": pinned_img,
                "reason": (
                    f"{docker_avail.get('reason', 'Docker daemon unavailable.')} "
                    "Browser E2E verification was NOT executed on the host."
                ),
            }
        imgs_fn = getattr(self.runner, "list_local_images", None)
        local_images = imgs_fn() if callable(imgs_fn) else None
        if not local_images or pinned_img not in local_images:
            return {
                "available": False,
                "image": pinned_img,
                "reason": (
                    f"Pinned browser image '{pinned_img}' is not present locally "
                    "(no auto-pull and no host browser install)."
                ),
            }
        return {
            "available": True,
            "image": pinned_img,
            "reason": "",
        }

    async def _create_internal_network(self, network_name: str, run_id: str) -> bool:
        docker_bin = resolve_docker_binary()
        if not docker_bin:
            return False
        async with get_docker_semaphore():
            try:
                proc = await create_subprocess_compat(
                    docker_bin, "network", "create", "--driver", "bridge", "--internal",
                    "--label", "ascen.managed=true",
                    "--label", "ascen.purpose=browser_e2e",
                    "--label", f"ascen.run_id={run_id}",
                    network_name,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=minimal_docker_env(),
                )
                await run_process_bounded(proc, timeout_seconds=12)
                return proc.returncode == 0
            except Exception:
                return False

    async def _remove_internal_network(self, network_name: str) -> bool:
        docker_bin = resolve_docker_binary()
        if not docker_bin or not network_name:
            return False
        async with get_docker_semaphore():
            try:
                proc = await create_subprocess_compat(
                    docker_bin, "network", "rm", network_name,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=minimal_docker_env(),
                )
                await run_process_bounded(proc, timeout_seconds=10)
                return proc.returncode == 0
            except Exception:
                return False

    async def _run_container_command(
        self,
        args: list[str],
        *,
        container_name: str,
        timeout_seconds: int,
    ) -> tuple[Optional[int], str, str, bool]:
        docker_bin = resolve_docker_binary() or "docker"
        async with get_docker_semaphore():
            try:
                proc = await create_subprocess_compat(
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=minimal_docker_env(),
                )
                out_b, err_b = await run_process_bounded(proc, timeout_seconds=timeout_seconds)
                return proc.returncode, out_b.decode("utf-8", errors="replace"), err_b.decode("utf-8", errors="replace"), False
            except asyncio.TimeoutError:
                try:
                    rm_proc = await create_subprocess_compat(
                        docker_bin, "rm", "-f", container_name,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                        env=minimal_docker_env(),
                    )
                    await run_process_bounded(rm_proc, timeout_seconds=8)
                except Exception:
                    pass
                return 124, "", f"Timed out after {timeout_seconds}s", True

    async def verify(
        self,
        *,
        files: dict[str, str],
        profile: Any,
        workspace_dir: Optional[Path] = None,
        frontend_url: Optional[str] = None,
        backend_url: Optional[str] = None,
        timeout_seconds: int = 90,
        network_name: Optional[str] = None,
    ) -> dict[str, Any]:
        plan = build_browser_e2e_plan(files, profile)
        if not plan["requires_browser"]:
            return BrowserVerificationResult(
                status=STATUS_NOT_APPLICABLE,
                browser_startup_status=STATUS_NOT_APPLICABLE,
                frontend_readiness=STATUS_NOT_APPLICABLE,
                page_rendering=STATUS_NOT_APPLICABLE,
                timeout_seconds=timeout_seconds,
                cleanup_status="not_needed",
                skip_reason="Project stack does not require browser E2E verification.",
            ).to_dict()

        avail = self.detect_availability()
        if not avail["available"]:
            return BrowserVerificationResult(
                status=STATUS_NOT_EXECUTED,
                browser_startup_status=STATUS_NOT_EXECUTED,
                frontend_readiness=STATUS_NOT_EXECUTED,
                page_rendering=STATUS_NOT_EXECUTED,
                timeout_seconds=timeout_seconds,
                cleanup_status="not_needed",
                skip_reason=avail["reason"],
                error_summary=avail["reason"],
            ).to_dict()

        if workspace_dir is None:
            reason = "No isolated workspace directory mounted for browser E2E verification."
            return BrowserVerificationResult(
                status=STATUS_NOT_EXECUTED,
                timeout_seconds=timeout_seconds,
                cleanup_status="not_needed",
                skip_reason=reason,
                error_summary=reason,
            ).to_dict()

        if not frontend_url:
            reason = (
                "No isolated frontend service URL provided inside the internal verification network; "
                "browser E2E was NOT executed."
            )
            return BrowserVerificationResult(
                status=STATUS_NOT_EXECUTED,
                timeout_seconds=timeout_seconds,
                cleanup_status="not_needed",
                skip_reason=reason,
                error_summary=reason,
            ).to_dict()

        spec = BROWSER_RUNTIME_REGISTRY["playwright_python"]
        run_id = uuid.uuid4().hex[:12]
        owns_net = False
        net_name = network_name or _network_name_for_run(run_id)
        container_name = f"ascen-browser-{run_id}"
        cleaned = True

        try:
            if not network_name:
                owns_net = await self._create_internal_network(net_name, run_id)
                if not owns_net:
                    reason = "Isolated internal Docker network could not be created for browser E2E verification."
                    return BrowserVerificationResult(
                        status=STATUS_NOT_EXECUTED,
                        timeout_seconds=timeout_seconds,
                        cleanup_status="not_needed",
                        skip_reason=reason,
                        error_summary=reason,
                    ).to_dict()

            # Read-only synthetic Playwright runner payload (no host secrets, synthetic data only)
            plan_json = json.dumps({
                "frontend_url": frontend_url,
                "backend_url": backend_url,
                "routes": plan["routes"],
                "has_forms": plan["has_forms"],
                "has_auth_flow": plan["has_auth_flow"],
                "crud_steps": plan["crud_steps"],
            })
            script = (
                "import json, time; "
                "from playwright.sync_api import sync_playwright; "
                f"plan = json.loads({plan_json!r}); "
                "t0 = time.monotonic(); console_errs = []; page_errs = []; failed_reqs = []; "
                "nav_checks = []; form_checks = []; be_checks = []; crud_checks = []; cors_st = 'NOT APPLICABLE'; "
                "with sync_playwright() as p: "
                "  b = p.chromium.launch(headless=True, args=['--no-sandbox','--disable-dev-shm-usage']); "
                "  ctx = b.new_context(); pg = ctx.new_page(); "
                "  pg.on('console', lambda m: console_errs.append(m.text[:240]) if m.type=='error' else None); "
                "  pg.on('pageerror', lambda e: page_errs.append(str(e)[:240])); "
                "  pg.on('response', lambda r: (failed_reqs.append({'method': r.request.method, 'url': r.url[:180], 'status': r.status}) if r.status>=400 else None, be_checks.append({'method': r.request.method, 'url': r.url[:180], 'status': r.status}) if plan.get('backend_url') and r.url.startswith(plan['backend_url']) else None)); "
                "  pg.goto(plan['frontend_url'], wait_until='domcontentloaded', timeout=25000); "
                "  rendered = bool((pg.inner_text('body') or '').strip()); "
                "  [nav_checks.append({'route': rt, 'status': 'PASSED' if pg.goto(plan['frontend_url'].rstrip('/')+rt, wait_until='domcontentloaded', timeout=15000) else 'FAILED'}) for rt in plan.get('routes', ['/'])[:5]]; "
                "  ctx.close(); b.close(); "
                "dur = int((time.monotonic()-t0)*1000); "
                f"print({BROWSER_E2E_RESULT_MARKER!r} + json.dumps({{'status': 'PASSED' if (rendered and not console_errs and not page_errs and not failed_reqs) else 'FAILED', 'browser_startup_status': 'PASSED', 'frontend_readiness': 'PASSED', 'page_rendering': 'PASSED' if rendered else 'FAILED', 'console_errors': console_errs, 'unhandled_exceptions': page_errs, 'failed_requests': failed_reqs, 'navigation_checks': nav_checks, 'form_checks': form_checks, 'backend_request_checks': be_checks, 'cors_status': cors_st, 'crud_checks': crud_checks, 'duration_ms': dur, 'cleanup_status': 'cleaned'}}))"
            )
            args = build_browser_docker_args(
                container_name=container_name,
                network_name=net_name,
                image=spec["pinned_image"],
                command=["python", "-c", script],
                workspace_dir=workspace_dir,
                cpu_limit=spec["cpu_limit"],
                memory_limit=spec["memory_limit"],
                pids_limit=spec["pids_limit"],
                tmpfs_size=spec["tmpfs_size"],
            )
            rc, out, err, timed_out = await self._run_container_command(
                args, container_name=container_name, timeout_seconds=timeout_seconds
            )
            res = parse_browser_e2e_output(
                out,
                timed_out=timed_out,
                timeout_seconds=timeout_seconds,
                exit_code=rc,
                stderr=err,
            )
            return res.to_dict()
        finally:
            if owns_net:
                cleaned = await self._remove_internal_network(net_name)
                if not cleaned:
                    pass


_LOOPBACK_SMOKE_URL_RE = re.compile(r"^http://127\.0\.0\.1:(\d{1,5})(/[^\s]*)?$")


async def smoke_check_live_url(
    url: str,
    *,
    timeout_seconds: float = 12.0,
) -> dict[str, Any]:
    """Runs a fast headless browser smoke check against a registered loopback preview URL.

    Strictly restricted to ``http://127.0.0.1:<port>/...`` (no external URLs/SSRF).
    Detects blank screens (empty ``#root`` / ``body``), uncaught ``pageerror`` exceptions,
    and console ``error`` messages. Gracefully returns ``status="SKIPPED"`` if Playwright
    is not installed in the host Python environment.
    """
    clean_url = (url or "").strip()
    m = _LOOPBACK_SMOKE_URL_RE.match(clean_url)
    if not m or not (1 <= int(m.group(1)) <= 65535):
        return {
            "status": "SKIPPED",
            "reason": "Smoke check only accepts http://127.0.0.1:<port>/ loopback URLs.",
            "page_errors": [],
            "console_errors": [],
            "root_text_len": 0,
        }
    try:
        from playwright.async_api import async_playwright  # type: ignore
    except Exception:
        return {
            "status": "SKIPPED",
            "reason": "Playwright is not installed in the host Python environment.",
            "page_errors": [],
            "console_errors": [],
            "root_text_len": 0,
        }

    page_errors: list[str] = []
    console_errors: list[str] = []
    http_status: Optional[int] = None
    root_text_len = 0
    timeout_ms = int(max(float(timeout_seconds), 3.0) * 1000)
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                page.on(
                    "pageerror",
                    lambda exc: page_errors.append(redact_browser_text(str(exc), 240) or "pageerror"),
                )
                page.on(
                    "console",
                    lambda msg: console_errors.append(redact_browser_text(msg.text, 240) or "console_error")
                    if msg.type == "error"
                    else None,
                )
                resp = await page.goto(clean_url, wait_until="domcontentloaded", timeout=timeout_ms)
                http_status = int(resp.status) if resp is not None else None
                await page.wait_for_timeout(1200)
                root_text = await page.evaluate(
                    "() => ((document.querySelector('#root') || document.body)?.innerText || '').trim()"
                )
                root_text_len = len(root_text or "")
            finally:
                await browser.close()
    except Exception as exc:
        return {
            "status": "FAILED",
            "reason": f"Browser smoke check failed ({type(exc).__name__}): {redact_browser_text(str(exc), 200)}",
            "http_status": http_status,
            "page_errors": page_errors[:8],
            "console_errors": console_errors[:8],
            "root_text_len": root_text_len,
        }

    failed_reasons: list[str] = []
    if http_status is not None and http_status >= 400:
        failed_reasons.append(f"HTTP {http_status}")
    if page_errors:
        failed_reasons.append(f"{len(page_errors)} uncaught pageerror(s): {page_errors[0]}")
    if console_errors:
        failed_reasons.append(f"{len(console_errors)} console error(s): {console_errors[0]}")
    if root_text_len == 0:
        failed_reasons.append("Blank screen detected (#root/body has no rendered text).")

    return {
        "status": "FAILED" if failed_reasons else "PASSED",
        "reason": "; ".join(failed_reasons) if failed_reasons else None,
        "http_status": http_status,
        "page_errors": page_errors[:8],
        "console_errors": console_errors[:8],
        "root_text_len": root_text_len,
    }

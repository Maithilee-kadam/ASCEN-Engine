import ast
import fnmatch
import re
from pathlib import Path
from typing import Any, Optional

_JS_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".css", ".scss", ".json")
_JS_IMPORT_RE = re.compile(
    r"""(?:import\s*\(\s*|import\s+(?:[\s\S]*?\s+from\s+)?|export\s+(?:[\s\S]*?\s+from\s+)?|require\s*\(\s*)["']([^"']+)["']"""
)
_JAVA_IMPORT_RE = re.compile(r"^\s*import\s+(?:static\s+)?([\w.]+)(?:\.\*)?;", re.MULTILINE)
_PY_IMPORT_RE = re.compile(r"^\s*(?:from\s+(\.*[\w.]*)\s+import\s+([\w*, ()]+)|import\s+([\w., ]+))", re.MULTILINE)

_FASTAPI_PREFIX_RE = re.compile(r"""APIRouter\s*\([^)]*prefix\s*=\s*["']([^"']+)["']""", re.DOTALL)
_FASTAPI_ROUTE_RE = re.compile(
    r"""@\s*(?:router|app|\w+_router)\s*\.\s*(get|post|put|patch|delete|websocket)\s*\(\s*["']([^"']*)["']""",
    re.IGNORECASE,
)
_FLASK_BP_RE = re.compile(r"""Blueprint\s*\([^)]*url_prefix\s*=\s*["']([^"']+)["']""", re.DOTALL)
_FLASK_ROUTE_RE = re.compile(
    r"""@\s*(?:app|bp|\w+_bp)\s*\.\s*route\s*\(\s*["']([^"']+)["'](?:[^)]*methods\s*=\s*\[([^\]]+)\])?""",
    re.IGNORECASE,
)
_SPRING_CLASS_MAP_RE = re.compile(r"""@RequestMapping\s*\(\s*(?:value\s*=\s*)?["']([^"']+)["']""")
_SPRING_METHOD_MAP_RE = re.compile(
    r"""@(Get|Post|Put|Patch|Delete)Mapping\s*(?:\(\s*(?:(?:value|path)\s*=\s*)?["']?([^"')]+)?["']?\s*\))?"""
)
_FRONTEND_API_CALL_RE = re.compile(
    r"""(?:fetch|request|axios\.(?:get|post|put|patch|delete))\s*\(\s*[`"']([^`"'\s]+)[`"']""",
    re.IGNORECASE,
)
_REACT_COMPONENT_RE = re.compile(
    r"(?:export\s+default\s+function\s+([A-Z]\w*)|export\s+function\s+([A-Z]\w*)|function\s+([A-Z]\w*)\s*\()"
)
_SQLALCHEMY_MODEL_RE = re.compile(r"class\s+(\w+)\s*\([^)]*\b(?:Base|db\.Model)\b[^)]*\):")
_JAVA_ENTITY_RE = re.compile(r"@Entity\b[\s\S]{0,120}\bclass\s+(\w+)")
_EXPRESS_ROUTE_RE = re.compile(
    r"""\b(?:app|router|\w+Router)\s*\.\s*(get|post|put|patch|delete)\s*\(\s*["']([^"']+)["']""",
    re.IGNORECASE,
)
_GO_ROUTE_RE = re.compile(
    r"""(?:http\.HandleFunc\s*\(\s*["']([^"']+)["']|\b[a-zA-Z_]\w*\s*\.\s*(GET|POST|PUT|PATCH|DELETE)\s*\(\s*["']([^"']+)["'])"""
)

# Multi-language symbol regexes (bounded single-line / safe, zero ReDoS risk)
_JS_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("class", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)\b")),
    ("interface", re.compile(r"^\s*(?:export\s+)?interface\s+([A-Za-z_$][\w$]*)\b")),
    ("type", re.compile(r"^\s*(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*=")),
    ("enum", re.compile(r"^\s*(?:export\s+)?enum\s+([A-Za-z_$][\w$]*)\b")),
    ("function", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\*?\s+([A-Za-z_$][\w$]*)\s*\(")),
    ("function", re.compile(r"^\s*(?:export\s+)?(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>")),
)
_JAVA_CS_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("class", re.compile(r"^\s*(?:(?:public|private|protected|abstract|final|static|sealed|partial|internal)\s+)*(?:class|record)\s+([A-Za-z_]\w*)\b")),
    ("interface", re.compile(r"^\s*(?:(?:public|private|protected|internal)\s+)*interface\s+([A-Za-z_]\w*)\b")),
    ("enum", re.compile(r"^\s*(?:(?:public|private|protected|internal)\s+)*enum\s+([A-Za-z_]\w*)\b")),
    ("method", re.compile(r"^\s*(?:public|private|protected|internal)\s+(?:(?:static|final|async|virtual|override|abstract|synchronized|Task<[^>]+>|[\w<>\[\],.?]+)\s+)+([A-Za-z_]\w*)\s*\([^;]*$")),
)
_GO_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("struct", re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+struct\b")),
    ("interface", re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+interface\b")),
    ("method", re.compile(r"^\s*func\s+\([^)]+\)\s+([A-Za-z_]\w*)\s*\(")),
    ("function", re.compile(r"^\s*func\s+([A-Za-z_]\w*)\s*\(")),
)
_RUST_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("struct", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?struct\s+([A-Za-z_]\w*)\b")),
    ("enum", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?enum\s+([A-Za-z_]\w*)\b")),
    ("trait", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?trait\s+([A-Za-z_]\w*)\b")),
    ("function", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)\b")),
)
_PHP_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("class", re.compile(r"^\s*(?:(?:abstract|final)\s+)?class\s+([A-Za-z_]\w*)\b")),
    ("interface", re.compile(r"^\s*interface\s+([A-Za-z_]\w*)\b")),
    ("trait", re.compile(r"^\s*trait\s+([A-Za-z_]\w*)\b")),
    ("function", re.compile(r"^\s*(?:(?:public|private|protected|static)\s+)*function\s+([A-Za-z_]\w*)\s*\(")),
)
_CPP_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("class", re.compile(r"^\s*class\s+([A-Za-z_]\w*)\b")),
    ("struct", re.compile(r"^\s*(?:typedef\s+)?struct\s+([A-Za-z_]\w*)\b")),
    ("function", re.compile(r"^\s*(?:[\w:*&<>]+\s+)+([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:const\s*)?\{?\s*$")),
)
_PY_SYMBOL_FALLBACK_RE = re.compile(r"^([ \t]*)(?:async\s+)?(def|class)\s+([A-Za-z_]\w*)\s*[:(]")
_CONTROL_KEYWORDS = frozenset({"if", "for", "while", "switch", "catch", "return", "else", "elif", "new", "sizeof"})


def _normalize_posix_parts(parts: list[str]) -> str:
    out: list[str] = []
    for seg in parts:
        if seg in ("", "."):
            continue
        if seg == "..":
            if out:
                out.pop()
        else:
            out.append(seg)
    return "/".join(out)


def _resolve_js_import(src_path: str, spec: str, file_set: set[str]) -> tuple[Optional[str], bool]:
    """Resolves a JS/TS import specifier. Returns (resolved_path_or_none, is_local_spec)."""
    s = (spec or "").strip()
    is_local = s.startswith("./") or s.startswith("../") or s.startswith("@/")
    if not is_local:
        return None, False

    if s.startswith("@/"):
        raw_base = "src/" + s[2:]
    else:
        parent = Path(src_path).parent.as_posix()
        raw_base = f"{parent}/{s}" if parent != "." else s

    base = _normalize_posix_parts(raw_base.split("/"))
    candidates = [base]
    for ext in _JS_EXTS:
        candidates.append(f"{base}{ext}")
    for ext in (".js", ".jsx", ".ts", ".tsx", ".mjs"):
        candidates.append(f"{base}/index{ext}")

    for cand in candidates:
        if cand in file_set:
            return cand, True
    return None, True


def _resolve_python_import(
    src_path: str,
    module: str,
    level: int,
    names: list[str],
    file_set: set[str],
) -> tuple[list[str], list[str]]:
    """Resolves internal Python imports (relative or project-rooted) against indexed files."""
    resolved: list[str] = []
    missing: list[str] = []
    src_dir = Path(src_path).parent

    def _try_module_candidates(mod_path: str) -> Optional[str]:
        rel = mod_path.replace(".", "/").strip("/")
        if not rel:
            return None
        for cand in (f"{rel}.py", f"{rel}/__init__.py"):
            norm = _normalize_posix_parts(cand.split("/"))
            if norm in file_set:
                return norm
        # Handle monorepo subdirs like backend/app/...
        for prefix in ("backend/", "src/"):
            for cand in (f"{prefix}{rel}.py", f"{prefix}{rel}/__init__.py"):
                norm = _normalize_posix_parts(cand.split("/"))
                if norm in file_set:
                    return norm
        return None

    if level > 0:
        anchor = src_dir
        for _ in range(level - 1):
            anchor = anchor.parent
        anchor_str = "" if anchor.as_posix() == "." else anchor.as_posix()
        if module:
            full = f"{anchor_str}/{module.replace('.', '/')}" if anchor_str else module.replace(".", "/")
            target = _normalize_posix_parts(full.split("/"))
            hit = None
            for cand in (f"{target}.py", f"{target}/__init__.py"):
                if cand in file_set:
                    hit = cand
                    break
            if hit:
                resolved.append(hit)
            else:
                # Implicit namespace package import (e.g., `from .routers import auth, items`)
                sub_hits = []
                for nm in names:
                    if nm == "*":
                        continue
                    sub_t = _normalize_posix_parts(f"{target}/{nm}".split("/"))
                    for cand in (f"{sub_t}.py", f"{sub_t}/__init__.py"):
                        if cand in file_set:
                            sub_hits.append(cand)
                            break
                if sub_hits:
                    resolved.extend(sub_hits)
                else:
                    missing.append(("." * level) + module)
        else:
            for nm in names:
                if nm == "*":
                    continue
                full = f"{anchor_str}/{nm}" if anchor_str else nm
                target = _normalize_posix_parts(full.split("/"))
                hit = None
                for cand in (f"{target}.py", f"{target}/__init__.py"):
                    if cand in file_set:
                        hit = cand
                        break
                if hit:
                    resolved.append(hit)
                else:
                    missing.append(("." * level) + nm)
        return resolved, missing

    # Absolute import: resolve only if it matches an internal file (ignore stdlib/third-party)
    if module:
        hit = _try_module_candidates(module)
        if hit:
            resolved.append(hit)
        else:
            # Implicit namespace package import (e.g., `from app.routers import auth, items`)
            sub_hits: list[str] = []
            for nm in names:
                if nm == "*":
                    continue
                sub_hit = _try_module_candidates(f"{module}.{nm}")
                if sub_hit:
                    sub_hits.append(sub_hit)
            if sub_hits:
                resolved.extend(sub_hits)
            elif any(module.startswith(p) for p in ("app.", "src.", "backend.")):
                missing.append(module)
    else:
        for nm in names:
            hit = _try_module_candidates(nm)
            if hit:
                resolved.append(hit)
    return resolved, missing


def _extract_python_imports(src_path: str, content: str, file_set: set[str]) -> tuple[list[str], list[str]]:
    resolved: list[str] = []
    missing: list[str] = []
    try:
        tree = ast.parse(content, filename=src_path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names if alias.name]
                r, m = _resolve_python_import(src_path, "", 0, names, file_set)
                resolved.extend(r)
                missing.extend(m)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                names = [alias.name for alias in node.names if alias.name]
                r, m = _resolve_python_import(src_path, mod, node.level or 0, names, file_set)
                resolved.extend(r)
                missing.extend(m)
    except SyntaxError:
        # Safe regex fallback so broken files still report their neighbors
        for from_mod, from_names, direct_mod in _PY_IMPORT_RE.findall(content[:16000]):
            if from_mod:
                level = len(from_mod) - len(from_mod.lstrip("."))
                mod = from_mod.lstrip(".")
                names = [n.strip().split(" ")[0] for n in from_names.replace("(", "").replace(")", "").split(",") if n.strip()]
                r, m = _resolve_python_import(src_path, mod, level, names, file_set)
                resolved.extend(r)
                missing.extend(m)
            elif direct_mod:
                names = [n.strip().split(" ")[0] for n in direct_mod.split(",") if n.strip()]
                r, m = _resolve_python_import(src_path, "", 0, names, file_set)
                resolved.extend(r)
                missing.extend(m)

    # Deduplicate while preserving order, excluding self-import
    clean_res = list(dict.fromkeys(p for p in resolved if p != src_path))
    clean_miss = list(dict.fromkeys(missing))
    return clean_res, clean_miss


def _detect_circular_imports(imports_map: dict[str, list[str]], max_cycles: int = 20) -> list[list[str]]:
    """Finds circular import chains cleanly using iterative-safe DFS with bounded output."""
    cycles: list[list[str]] = []
    seen_sets: set[tuple[str, ...]] = set()
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    stack: list[str] = []

    def _dfs(node: str) -> None:
        if len(cycles) >= max_cycles:
            return
        state[node] = 1
        stack.append(node)
        for nxt in imports_map.get(node, ()):
            if nxt not in imports_map:
                continue
            st = state.get(nxt, 0)
            if st == 1:
                idx = stack.index(nxt)
                raw_cycle = stack[idx:]
                # Canonicalize rotation so A->B->A and B->A->B deduplicate
                min_i = min(range(len(raw_cycle)), key=lambda i: raw_cycle[i])
                canon = tuple(raw_cycle[min_i:] + raw_cycle[:min_i])
                if canon not in seen_sets:
                    seen_sets.add(canon)
                    cycles.append(list(canon) + [canon[0]])
            elif st == 0:
                _dfs(nxt)
                if len(cycles) >= max_cycles:
                    break
        stack.pop()
        state[node] = 2

    for path in sorted(imports_map.keys()):
        if state.get(path, 0) == 0:
            _dfs(path)
            if len(cycles) >= max_cycles:
                break
    return cycles


def build_import_graph(files: dict[str, str]) -> dict[str, Any]:
    """Builds a full workspace import graph with reverse edges, missing local imports, and cycles."""
    file_set = set(files.keys())
    imports: dict[str, list[str]] = {}
    missing: dict[str, list[str]] = {}
    imported_by: dict[str, list[str]] = {p: [] for p in file_set}

    java_suffix_map: dict[str, str] = {}
    for p in file_set:
        if p.endswith(".java"):
            dotted = p[:-5].replace("/", ".")
            java_suffix_map[dotted] = p

    for rel in sorted(file_set):
        content = files[rel]
        ext = Path(rel).suffix.lower()
        resolved: list[str] = []
        miss: list[str] = []

        if ext in (".py", ".pyi"):
            resolved, miss = _extract_python_imports(rel, content, file_set)
        elif ext in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
            for spec in _JS_IMPORT_RE.findall(content[:24000]):
                hit, is_local = _resolve_js_import(rel, spec, file_set)
                if hit and hit != rel:
                    resolved.append(hit)
                elif is_local and not hit:
                    miss.append(spec)
        elif ext == ".java":
            for imp in _JAVA_IMPORT_RE.findall(content[:24000]):
                for dotted, target in java_suffix_map.items():
                    if dotted.endswith(imp) and target != rel:
                        resolved.append(target)
                        break

        dedup_res = list(dict.fromkeys(resolved))
        dedup_miss = list(dict.fromkeys(miss))
        imports[rel] = dedup_res
        if dedup_miss:
            missing[rel] = dedup_miss[:20]
        for tgt in dedup_res:
            if tgt in imported_by and rel not in imported_by[tgt]:
                imported_by[tgt].append(rel)

    for k in imported_by:
        imported_by[k].sort()

    cycles = _detect_circular_imports(imports)
    return {
        "imports": imports,
        "imported_by": {k: v for k, v in imported_by.items() if v},
        "missing_imports": missing,
        "circular_imports": cycles,
    }


def _normalize_route_for_match(path: str) -> str:
    clean = (path or "").strip()
    clean = re.sub(r"\?.*$", "", clean)
    clean = re.sub(r"\$\{[^}]+\}", "{param}", clean)
    clean = re.sub(r"\{[^}]+\}", "{param}", clean)
    clean = re.sub(r":[A-Za-z_]\w*", "{param}", clean)
    clean = re.sub(r"/{2,}", "/", clean)
    if len(clean) > 1:
        clean = clean.rstrip("/")
    return clean.lower()


def _join_route(prefix: str, path: str) -> str:
    p1 = (prefix or "").rstrip("/")
    p2 = (path or "").strip()
    if not p2:
        return p1 or "/"
    if not p2.startswith("/"):
        p2 = "/" + p2
    return re.sub(r"/{2,}", "/", f"{p1}{p2}") or "/"


def build_api_map(files: dict[str, str]) -> dict[str, Any]:
    """Extracts backend endpoints, DB models, services, React pages/components,
    frontend API client calls, and matches frontend <-> backend route links.
    """
    endpoints: list[dict[str, str]] = []
    frontend_calls: list[dict[str, str]] = []
    react_components: list[dict[str, str]] = []
    db_models: list[dict[str, str]] = []
    services: list[str] = []

    for rel in sorted(files.keys()):
        content = files[rel]
        ext = Path(rel).suffix.lower()
        low = rel.lower()

        if "service" in low and ext in (".py", ".js", ".ts", ".java"):
            services.append(rel)

        # Python: FastAPI / Flask / SQLAlchemy
        if ext == ".py":
            fa_pref_m = _FASTAPI_PREFIX_RE.search(content[:6000])
            fa_prefix = fa_pref_m.group(1) if fa_pref_m else ""
            for method, rpath in _FASTAPI_ROUTE_RE.findall(content):
                full_path = _join_route(fa_prefix, rpath)
                endpoints.append({
                    "framework": "fastapi",
                    "method": method.upper(),
                    "path": full_path,
                    "file": rel,
                })
            fl_pref_m = _FLASK_BP_RE.search(content[:6000])
            fl_prefix = fl_pref_m.group(1) if fl_pref_m else ""
            for rpath, methods_raw in _FLASK_ROUTE_RE.findall(content):
                methods = [m.strip(" '\"") for m in methods_raw.split(",") if m.strip()] if methods_raw else ["GET"]
                full_path = _join_route(fl_prefix, rpath)
                for m in methods:
                    endpoints.append({
                        "framework": "flask",
                        "method": m.upper(),
                        "path": full_path,
                        "file": rel,
                    })
            for model_name in _SQLALCHEMY_MODEL_RE.findall(content):
                db_models.append({"name": model_name, "file": rel, "framework": "sqlalchemy"})

        # Java: Spring Boot
        elif ext == ".java":
            cls_m = _SPRING_CLASS_MAP_RE.search(content[:8000])
            cls_prefix = cls_m.group(1) if cls_m else ""
            for method, rpath in _SPRING_METHOD_MAP_RE.findall(content):
                full_path = _join_route(cls_prefix, rpath or "")
                endpoints.append({
                    "framework": "spring-boot",
                    "method": method.upper(),
                    "path": full_path,
                    "file": rel,
                })
            for entity_name in _JAVA_ENTITY_RE.findall(content):
                db_models.append({"name": entity_name, "file": rel, "framework": "jpa"})

        # JS / TS / React frontend & Express/Node backend
        elif ext in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
            for method, rpath in _EXPRESS_ROUTE_RE.findall(content):
                endpoints.append({
                    "framework": "express",
                    "method": method.upper(),
                    "path": _join_route("", rpath),
                    "file": rel,
                })
            for call_path in _FRONTEND_API_CALL_RE.findall(content):
                if call_path.startswith("/") or "${" in call_path or "/api/" in call_path:
                    frontend_calls.append({"path": call_path, "file": rel})
            if ext in (".jsx", ".tsx") or "pages/" in low or "components/" in low:
                comps = []
                for g1, g2, g3 in _REACT_COMPONENT_RE.findall(content):
                    name = g1 or g2 or g3
                    if name and name not in comps:
                        comps.append(name)
                if comps or "pages/" in low or "components/" in low:
                    react_components.append({
                        "file": rel,
                        "components": comps[:6],
                        "kind": "page" if "pages/" in low else "component",
                    })

        # Go HTTP / Gin / Fiber / Chi routes
        elif ext == ".go":
            for handle_path, method, gin_path in _GO_ROUTE_RE.findall(content):
                if handle_path:
                    endpoints.append({
                        "framework": "go-http",
                        "method": "ANY",
                        "path": _join_route("", handle_path),
                        "file": rel,
                    })
                elif method and gin_path:
                    endpoints.append({
                        "framework": "go",
                        "method": method.upper(),
                        "path": _join_route("", gin_path),
                        "file": rel,
                    })

    # Link frontend calls to backend endpoints (exact suffix or normalized match)
    links: list[dict[str, str]] = []
    seen_links: set[tuple[str, str, str]] = set()
    norm_endpoints = [
        (ep, _normalize_route_for_match(ep["path"]))
        for ep in endpoints
    ]
    for call in frontend_calls:
        c_norm = _normalize_route_for_match(call["path"])
        if not c_norm or c_norm == "/":
            continue
        for ep, ep_norm in norm_endpoints:
            if not ep_norm or ep_norm == "/":
                continue
            if c_norm == ep_norm or ep_norm.endswith(c_norm) or c_norm.endswith(ep_norm):
                key = (call["file"], call["path"], ep["file"], ep["path"])
                if key not in seen_links:
                    seen_links.add(key)
                    links.append({
                        "frontend_file": call["file"],
                        "frontend_path": call["path"],
                        "backend_file": ep["file"],
                        "backend_method": ep["method"],
                        "backend_path": ep["path"],
                    })

    return {
        "endpoints": endpoints[:120],
        "frontend_calls": frontend_calls[:120],
        "react_components": react_components[:120],
        "database_models": db_models[:80],
        "services": services[:80],
        "links": links[:120],
    }


def slice_file_lines(
    content: str,
    *,
    start_line: int = 1,
    end_line: int = 200,
    max_chars: int = 10000,
) -> dict[str, Any]:
    """Returns 1-indexed line-numbered content slice with truncation metadata."""
    lines = (content or "").splitlines()
    total_lines = len(lines)
    if total_lines == 0:
        return {
            "start_line": 1,
            "end_line": 0,
            "total_lines": 0,
            "truncated": False,
            "content": "",
        }
    s = max(1, int(start_line or 1))
    e = min(total_lines, max(s, int(end_line or (s + 199))))
    rendered_lines: list[str] = []
    used = 0
    truncated = e < total_lines
    actual_end = s - 1
    for lineno in range(s, e + 1):
        entry = f"{lineno:>5}: {lines[lineno - 1]}"
        if rendered_lines and used + len(entry) + 1 > max_chars:
            truncated = True
            break
        rendered_lines.append(entry)
        used += len(entry) + 1
        actual_end = lineno
    return {
        "start_line": s,
        "end_line": max(actual_end, s - 1),
        "total_lines": total_lines,
        "truncated": truncated,
        "content": "\n".join(rendered_lines),
    }


def _clean_sig(raw_line: str, redactor=None) -> str:
    sig = " ".join((raw_line or "").strip().split())[:160]
    if redactor is not None:
        sig, _ = redactor(sig)
    return sig


def extract_file_symbols(
    rel_path: str,
    content: str,
    *,
    max_symbols: int = 80,
    redactor=None,
) -> list[dict[str, Any]]:
    """Extracts read-only symbol outline (classes, interfaces, structs, functions, methods).

    Uses Python `ast.parse` for Python files (with safe regex fallback on SyntaxError)
    and safe single-line regexes for JS/TS, Java/Kotlin/C#, Go, Rust, PHP, and C/C++.
    Never mutates files and redacts signatures when a redactor is provided.
    """
    text = content or ""
    if not text.strip():
        return []
    ext = Path(rel_path).suffix.lower()
    lines = text.splitlines()
    symbols: list[dict[str, Any]] = []

    if ext in (".py", ".pyi"):
        try:
            tree = ast.parse(text, filename=rel_path)

            def _visit_body(nodes: list[ast.stmt], parent: str = "") -> None:
                for node in nodes:
                    if len(symbols) >= max_symbols:
                        return
                    if isinstance(node, ast.ClassDef):
                        qname = f"{parent}.{node.name}" if parent else node.name
                        sig_line = lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else f"class {node.name}:"
                        symbols.append(
                            {
                                "path": rel_path,
                                "name": node.name,
                                "qualified_name": qname,
                                "kind": "class",
                                "line": int(node.lineno),
                                "end_line": int(getattr(node, "end_lineno", node.lineno) or node.lineno),
                                "signature": _clean_sig(sig_line, redactor),
                            }
                        )
                        _visit_body(node.body, parent=qname)
                    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        qname = f"{parent}.{node.name}" if parent else node.name
                        sig_line = lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else f"def {node.name}():"
                        symbols.append(
                            {
                                "path": rel_path,
                                "name": node.name,
                                "qualified_name": qname,
                                "kind": "method" if parent else "function",
                                "line": int(node.lineno),
                                "end_line": int(getattr(node, "end_lineno", node.lineno) or node.lineno),
                                "signature": _clean_sig(sig_line, redactor),
                            }
                        )

            _visit_body(tree.body)
            return symbols[:max_symbols]
        except SyntaxError:
            for idx, line in enumerate(lines, start=1):
                if len(symbols) >= max_symbols:
                    break
                m = _PY_SYMBOL_FALLBACK_RE.match(line)
                if m:
                    indent, kw, name = m.groups()
                    kind = "class" if kw == "class" else ("method" if indent else "function")
                    symbols.append(
                        {
                            "path": rel_path,
                            "name": name,
                            "qualified_name": name,
                            "kind": kind,
                            "line": idx,
                            "end_line": idx,
                            "signature": _clean_sig(line, redactor),
                        }
                    )
            return symbols

    if ext in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
        patterns = _JS_SYMBOL_PATTERNS
    elif ext in (".java", ".kt", ".cs"):
        patterns = _JAVA_CS_SYMBOL_PATTERNS
    elif ext == ".go":
        patterns = _GO_SYMBOL_PATTERNS
    elif ext == ".rs":
        patterns = _RUST_SYMBOL_PATTERNS
    elif ext == ".php":
        patterns = _PHP_SYMBOL_PATTERNS
    elif ext in (".c", ".h", ".cpp", ".hpp", ".cc", ".cxx"):
        patterns = _CPP_SYMBOL_PATTERNS
    else:
        return []

    seen_at: set[tuple[int, str]] = set()
    for idx, line in enumerate(lines, start=1):
        if len(symbols) >= max_symbols:
            break
        if len(line) > 320:
            continue
        for kind, pat in patterns:
            m = pat.match(line)
            if not m:
                continue
            name = m.group(1)
            if not name or name.lower() in _CONTROL_KEYWORDS:
                continue
            key = (idx, name)
            if key in seen_at:
                break
            seen_at.add(key)
            symbols.append(
                {
                    "path": rel_path,
                    "name": name,
                    "qualified_name": name,
                    "kind": kind,
                    "line": idx,
                    "end_line": idx,
                    "signature": _clean_sig(line, redactor),
                }
            )
            break
    return symbols


def find_symbols(
    files: dict[str, str],
    query: str = "",
    *,
    path_glob: str = "",
    kind: str = "",
    max_results: int = 30,
    redactor=None,
) -> list[dict[str, Any]]:
    """Read-only, secret-redacted multi-language symbol lookup across indexed workspace files."""
    needle = (query or "").strip().lower()
    glob_clean = (path_glob or "").strip().replace("\\", "/")
    kind_clean = (kind or "").strip().lower()
    cap = max(1, min(int(max_results or 30), 80))

    scored: list[tuple[int, str, int, dict[str, Any]]] = []
    for rel in sorted(files.keys()):
        if glob_clean and not fnmatch.fnmatch(rel, glob_clean) and glob_clean.lower() not in rel.lower():
            continue
        for sym in extract_file_symbols(rel, files[rel], max_symbols=120, redactor=redactor):
            if kind_clean and sym["kind"] != kind_clean:
                continue
            name_low = sym["name"].lower()
            qname_low = sym["qualified_name"].lower()
            if not needle:
                rank = 3
            elif name_low == needle or qname_low == needle:
                rank = 0
            elif name_low.startswith(needle) or qname_low.startswith(needle):
                rank = 1
            elif needle in name_low or needle in qname_low:
                rank = 2
            else:
                continue
            scored.append((rank, rel, sym["line"], sym))

    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in scored[:cap]]


def search_files_literal(
    files: dict[str, str],
    query: str,
    *,
    path_glob: str = "",
    max_matches: int = 40,
    redactor=None,
) -> list[dict[str, Any]]:
    """Safe literal case-insensitive search (no regex/ReDoS risk) across indexed files."""
    needle = (query or "").strip().lower()
    if not needle:
        return []
    glob_clean = (path_glob or "").strip().replace("\\", "/")
    matches: list[dict[str, Any]] = []
    for rel in sorted(files.keys()):
        if glob_clean and not fnmatch.fnmatch(rel, glob_clean) and glob_clean.lower() not in rel.lower():
            continue
        text = files[rel]
        if needle not in text.lower():
            continue
        for idx, line in enumerate(text.splitlines(), start=1):
            if needle in line.lower():
                snippet = line.strip()[:240]
                if redactor is not None:
                    snippet, _ = redactor(snippet)
                matches.append({"path": rel, "line": idx, "snippet": snippet})
                if len(matches) >= max_matches:
                    return matches
    return matches


# ---------------------------------------------------------------------------
# Phase 1: Staged-file integration & reachability checker
# ---------------------------------------------------------------------------

_JS_DYNAMIC_IMPORT_RE = re.compile(
    r"""\bimport\s*\(\s*(?:/\*[\s\S]*?\*/\s*)?["']([^"']+)["']\s*\)"""
)
_JS_IMPORT_GLOB_RE = re.compile(
    r"""import\.meta\.glob(?:Eager)?\s*\(\s*["']([^"']+)["']"""
)
_REACT_CREATE_CONTEXT_RE = re.compile(r"\bcreateContext\s*[<(]")
_REACT_PROVIDER_DEF_RE = re.compile(r"(?:function|const|class)\s+([A-Z]\w*Provider)\b")
_REACT_EXPORT_COMPONENT_RE = re.compile(
    r"(?:export\s+default\s+function\s+([A-Z]\w*)|export\s+(?:const|let)\s+([A-Z]\w*)\s*=|export\s+function\s+([A-Z]\w*)|export\s+default\s+([A-Z]\w*)\s*;)"
)
_FASTAPI_APP_RE = re.compile(r"\bFastAPI\s*\(")
_FASTAPI_ROUTER_DEF_RE = re.compile(r"\b([A-Za-z_]\w*)\s*=\s*APIRouter\s*\(")
_FASTAPI_INCLUDE_ROUTER_RE = re.compile(r"\binclude_router\s*\(\s*([^,\)\s]+)")
_FLASK_APP_RE = re.compile(r"\bFlask\s*\(")
_FLASK_BP_DEF_RE = re.compile(r"\b([A-Za-z_]\w*)\s*=\s*Blueprint\s*\(")
_FLASK_REG_BP_RE = re.compile(r"\bregister_blueprint\s*\(\s*([^,\)\s]+)")
_EXPRESS_APP_RE = re.compile(r"\bexpress\s*\(")
_EXPRESS_ROUTER_DEF_RE = re.compile(
    r"(?:express\.Router\s*\(|\bRouter\s*\()"
)
_EXPRESS_USE_RE = re.compile(r"\.\s*use\s*\(")
_SPRING_APP_RE = re.compile(r"@SpringBootApplication\b")
_SPRING_SCAN_RE = re.compile(r"""@ComponentScan\s*\([^)]*["']([\w.]+)["']""")
_SPRING_BEAN_RE = re.compile(r"@(?:RestController|Controller|Service|Component|Repository)\b")
_JAVA_PACKAGE_RE = re.compile(r"^\s*package\s+([\w.]+)\s*;", re.MULTILINE)

_TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec|e2e|cypress|playwright)(?:/|$)"
    r"|\.(?:test|spec)\.[^/]+$"
    r"|(?:^|/)test_[^/]+\.py$"
    r"|(?:^|/)[^/]+_test\.(?:py|go)$"
    r"|Tests?\.java$"
    r"|(?:^|/)conftest\.py$",
    re.IGNORECASE,
)
_EXCLUDED_SEGMENTS = frozenset({
    "types", "dto", "dtos", "model", "models", "entity", "entities",
    "schema", "schemas", "interfaces", "scripts", "script", "bin",
    "cli", "migrations", "migration", "alembic", "seeders", "docs",
    "assets", "public", "static", "fixtures", "mocks", "__mocks__",
})
_CONFIG_NAME_RE = re.compile(
    r"^(?:vite|vitest|webpack|rollup|babel|postcss|tailwind|jest|eslint|prettier|next|nuxt|astro|svelte|angular|vue|playwright|cypress)\.config\."
    r"|^tsconfig(?:\.[^.]+)?\.json$"
    r"|^setup\.py$"
    r"|^manage\.py$"
    r"|^wsgi\.py$"
    r"|^asgi\.py$"
    r"|^seed\.py$"
    r"|^package(?:-lock)?\.json$"
    r"|^pyproject\.toml$"
    r"|^dockerfile$"
    r"|^makefile$",
    re.IGNORECASE,
)
_ENTRY_BASENAMES = frozenset({
    "main.jsx", "main.tsx", "main.js", "main.ts",
    "index.jsx", "index.tsx", "index.js", "index.ts",
    "app.jsx", "app.tsx", "app.js", "app.ts",
    "main.py", "app.py", "server.js", "server.ts", "server.mjs",
    "app.mjs", "index.mjs",
})
_ROUTER_FILE_RE = re.compile(r"(?:^|/)(?:routes?|router|app)\.[^/]+$", re.IGNORECASE)
_CODE_EXTS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".py", ".java"})


def _is_excluded_from_integration_check(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("/")
    p = Path(norm)
    name = p.name
    low_name = name.lower()
    ext = p.suffix.lower()

    if ext not in _CODE_EXTS:
        return True
    if low_name.endswith(".d.ts") or low_name == "__init__.py":
        return True
    if _TEST_FILE_RE.search(norm):
        return True
    if _CONFIG_NAME_RE.search(low_name):
        return True
    if low_name in ("types.ts", "types.js", "constants.ts", "constants.js"):
        return True
    if any(seg.lower() in _EXCLUDED_SEGMENTS for seg in p.parts[:-1]):
        return True
    # Entry points themselves are roots, never orphans
    if low_name in _ENTRY_BASENAMES and len(p.parts) <= 3:
        return True
    if ext == ".java" and low_name.endswith("application.java"):
        return True
    # Pure Java DTO/model/request/response classes
    if ext == ".java" and re.search(r"(?:dto|entity|model|request|response|repository)\.java$", low_name):
        return True
    return False


def _has_nextjs_dep(files: dict[str, str]) -> bool:
    import json
    for path, content in files.items():
        if Path(path).name.lower() != "package.json":
            continue
        try:
            pkg = json.loads(content)
            deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
            if "next" in deps:
                return True
        except Exception:
            continue
    return False


def _is_nextjs_auto_routed(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("/").lower()
    parts = norm.split("/")
    if "pages" in parts:
        return True
    if "app" in parts and Path(norm).stem in ("page", "layout", "loading", "error", "route", "template", "not-found", "default"):
        return True
    return False


def _frontend_root_prefix(rel_path: str) -> str:
    """Returns '' for root-level frontend apps or 'frontend' / sub-app dir if nested."""
    parts = rel_path.replace("\\", "/").split("/")
    if "src" in parts:
        idx = parts.index("src")
        return "/".join(parts[:idx])
    if len(parts) > 1:
        return parts[0]
    return ""


def _resolve_fe_alias(src_path: str, spec: str, file_set: set[str]) -> Optional[str]:
    """Resolves @/ alias relative to the same sub-app's src/ directory (e.g. frontend/src/)."""
    s = (spec or "").strip()
    if not s.startswith("@/"):
        return None
    sub = _frontend_root_prefix(src_path)
    base_prefix = f"{sub}/src/" if sub else "src/"
    raw = base_prefix + s[2:]
    base = _normalize_posix_parts(raw.split("/"))
    candidates = [base] + [f"{base}{ext}" for ext in _JS_EXTS] + [f"{base}/index{ext}" for ext in (".js", ".jsx", ".ts", ".tsx", ".mjs")]
    for cand in candidates:
        if cand in file_set:
            return cand
    return None


def _augment_js_import_graph(
    files: dict[str, str],
    base_graph: dict[str, Any],
) -> tuple[dict[str, list[str]], dict[str, list[str]], set[str]]:
    """Augments build_import_graph with dynamic import(), import.meta.glob, and nested @/ aliases."""
    file_set = set(files.keys())
    imports: dict[str, list[str]] = {k: list(v) for k, v in (base_graph.get("imports") or {}).items()}
    imported_by: dict[str, list[str]] = {k: list(v) for k, v in (base_graph.get("imported_by") or {}).items()}
    glob_matched: set[str] = set()

    def _add_edge(src: str, tgt: str) -> None:
        if not tgt or tgt == src or tgt not in file_set:
            return
        lst = imports.setdefault(src, [])
        if tgt not in lst:
            lst.append(tgt)
        rev = imported_by.setdefault(tgt, [])
        if src not in rev:
            rev.append(src)

    for rel, content in files.items():
        if Path(rel).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
            continue
        src_dir = Path(rel).parent
        # Dynamic import('...') and React.lazy(() => import('...'))
        for spec in _JS_DYNAMIC_IMPORT_RE.findall(content[:32000]):
            hit, _ = _resolve_js_import(rel, spec, file_set)
            if not hit:
                hit = _resolve_fe_alias(rel, spec, file_set)
            if hit:
                _add_edge(rel, hit)
        # Nested @/ static imports (e.g. frontend/src/)
        for spec in _JS_IMPORT_RE.findall(content[:24000]):
            if spec.startswith("@/"):
                hit = _resolve_fe_alias(rel, spec, file_set)
                if hit:
                    _add_edge(rel, hit)
        # Vite import.meta.glob('./pages/*.jsx')
        for pat in _JS_IMPORT_GLOB_RE.findall(content[:24000]):
            clean_pat = pat.lstrip("./")
            full_pat = (src_dir / clean_pat).as_posix() if src_dir.as_posix() != "." else clean_pat
            full_pat = _normalize_posix_parts(full_pat.split("/"))
            for cand in file_set:
                if fnmatch.fnmatch(cand, full_pat):
                    _add_edge(rel, cand)
                    glob_matched.add(cand)

    return imports, imported_by, glob_matched


def _detect_frontend_entry_points(
    files: dict[str, str],
    hint_entries: Optional[list[str]] = None,
) -> list[str]:
    entries: list[str] = []
    file_set = set(files.keys())
    for h in hint_entries or []:
        if h in file_set and Path(h).suffix.lower() in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
            if h not in entries:
                entries.append(h)
    for rel in sorted(file_set):
        low = Path(rel).name.lower()
        parts = rel.replace("\\", "/").split("/")
        if low in ("main.jsx", "main.tsx", "main.js", "main.ts", "index.jsx", "index.tsx", "index.js", "index.ts"):
            # Skip barrel index files deep inside components/pages/hooks/utils
            parent_low = parts[-2].lower() if len(parts) >= 2 else ""
            if low.startswith("index.") and parent_low not in ("src", "frontend", "client", "web", "app", ""):
                continue
            if rel not in entries:
                entries.append(rel)
    if not entries:
        for rel in sorted(file_set):
            if Path(rel).name.lower() in ("app.jsx", "app.tsx", "app.js", "app.ts"):
                entries.append(rel)
    return entries


def _reachable_from(roots: list[str], imports_map: dict[str, list[str]]) -> set[str]:
    visited: set[str] = set()
    queue = [r for r in roots if r in imports_map or r]
    while queue:
        cur = queue.pop(0)
        if cur in visited:
            continue
        visited.add(cur)
        for nxt in imports_map.get(cur, ()):
            if nxt not in visited:
                queue.append(nxt)
    return visited


def _suggest_fe_entry_points(rel_path: str, fe_entries: list[str], files: dict[str, str]) -> list[str]:
    sub = _frontend_root_prefix(rel_path)
    same_app = [e for e in fe_entries if _frontend_root_prefix(e) == sub]
    candidates = list(same_app)
    for cand in sorted(files.keys()):
        if _frontend_root_prefix(cand) != sub:
            continue
        low = Path(cand).name.lower()
        if low in ("app.jsx", "app.tsx", "app.js", "app.ts") or _ROUTER_FILE_RE.search(cand):
            if cand not in candidates:
                candidates.append(cand)
    return candidates[:5]


def _is_config_referenced(rel_path: str, files: dict[str, str]) -> bool:
    """Checks config-based registration (e.g., route manifest or config referencing the module stem)."""
    stem = Path(rel_path).stem
    if len(stem) < 4:
        return False
    stem_re = re.compile(rf"""["'][^"']*\b{re.escape(stem)}(?:\.[A-Za-z]+)?["']""")
    for other, content in files.items():
        if other == rel_path:
            continue
        low = Path(other).name.lower()
        if low in ("routes.js", "routes.jsx", "routes.ts", "routes.tsx", "router.js", "router.jsx", "router.ts", "router.tsx", "urls.py", "registry.js", "registry.ts"):
            if stem_re.search(content):
                return True
        if _CONFIG_NAME_RE.search(low) and stem_re.search(content):
            return True
    return False


def _find_python_entry_files(files: dict[str, str], pattern: re.Pattern[str], hint_entries: Optional[list[str]] = None) -> list[str]:
    found: list[str] = []
    for h in hint_entries or []:
        if h in files and h.endswith(".py") and pattern.search(files[h]):
            found.append(h)
    for rel in sorted(files.keys()):
        if rel.endswith(".py") and rel not in found and pattern.search(files[rel]):
            found.append(rel)
    return found


def check_staged_integration(
    current_files: dict[str, str],
    *,
    created_paths: list[str],
    base_files: Optional[dict[str, str]] = None,
    entry_points: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    """Checks whether newly created staged files are integrated into the application.

    Strictly scoped to ``created_paths`` (never flags pre-existing unused files).
    Returns advisory warning dicts with severity="warning".
    Reuses ``build_import_graph()`` and ``build_api_map()``.
    """
    base_set = set((base_files or {}).keys())
    targets = [
        p.replace("\\", "/").lstrip("/")
        for p in created_paths
        if p in current_files and p not in base_set
    ]
    if not targets:
        return []

    base_graph = build_import_graph(current_files)
    api_map = build_api_map(current_files)
    imports, imported_by, glob_matched = _augment_js_import_graph(current_files, base_graph)
    fe_entries = _detect_frontend_entry_points(current_files, entry_points)
    fe_reachable = _reachable_from(fe_entries, imports)
    has_next = _has_nextjs_dep(current_files)

    # Pre-index React component files from build_api_map
    react_map = {item["file"]: item for item in (api_map.get("react_components") or [])}

    # Pre-index Spring Boot application packages & ComponentScan overrides
    spring_apps: list[tuple[str, set[str]]] = []
    for rel, content in current_files.items():
        if rel.endswith(".java") and _SPRING_APP_RE.search(content):
            pkg_m = _JAVA_PACKAGE_RE.search(content)
            pkgs: set[str] = set()
            if pkg_m:
                pkgs.add(pkg_m.group(1))
            for scanned in _SPRING_SCAN_RE.findall(content):
                pkgs.add(scanned)
            spring_apps.append((rel, pkgs))

    # Pre-index backend app entry files
    fastapi_apps = _find_python_entry_files(current_files, _FASTAPI_APP_RE, entry_points)
    flask_apps = _find_python_entry_files(current_files, _FLASK_APP_RE, entry_points)
    express_apps = [
        rel for rel in sorted(current_files.keys())
        if Path(rel).suffix.lower() in (".js", ".ts", ".mjs", ".cjs")
        and _EXPRESS_APP_RE.search(current_files[rel])
        and not _EXPRESS_ROUTER_DEF_RE.search(current_files[rel])
    ]
    fastapi_reachable = _reachable_from(fastapi_apps, imports)
    flask_reachable = _reachable_from(flask_apps, imports)
    express_reachable = _reachable_from(express_apps, imports)

    warnings: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    def _emit(file_path: str, category: str, message: str, suggested_action: str, related: list[str]) -> None:
        key = (file_path, category)
        if key in seen_keys:
            return
        seen_keys.add(key)
        warnings.append(
            {
                "file_path": file_path,
                "category": category,
                "severity": "warning",
                "message": message,
                "suggested_action": suggested_action,
                "related_entry_points": related[:5],
            }
        )

    for rel in sorted(set(targets)):
        if _is_excluded_from_integration_check(rel):
            continue
        content = current_files.get(rel) or ""
        ext = Path(rel).suffix.lower()
        low_path = rel.lower()
        stem = Path(rel).stem
        low_stem = stem.lower()

        # --- FRONTEND (JS / TS / JSX / TSX) ---
        if ext in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
            # Skip Next.js file-system routed files
            if has_next and _is_nextjs_auto_routed(rel):
                continue

            # Express router check takes precedence for backend JS/TS route modules
            if _EXPRESS_ROUTER_DEF_RE.search(content):
                rev = imported_by.get(rel, [])
                mounted = rel in express_reachable and any(
                    _EXPRESS_USE_RE.search(current_files.get(r, "")) for r in rev
                )
                if not mounted:
                    _emit(
                        rel,
                        "unmounted_router",
                        f"New Express router '{rel}' is not mounted via app.use()/router.use() from an entry point.",
                        f"Import '{rel}' and mount it with app.use(...) in the Express entry file.",
                        express_apps or rev,
                    )
                continue

            # Skip standalone barrel index files unless they're directly requested entry points
            if Path(rel).stem.lower() == "index" and re.search(r"\bexport\s+(?:\*|\{)[\s\S]*?\bfrom\b", content):
                continue

            related_fe = _suggest_fe_entry_points(rel, fe_entries, current_files)
            rev = imported_by.get(rel, [])
            is_reachable = (rel in fe_reachable) or (rel in glob_matched) or _is_config_referenced(rel, current_files)

            is_context = (
                "/context/" in f"/{low_path}"
                or "/contexts/" in f"/{low_path}"
                or low_stem.endswith("context")
                or bool(_REACT_CREATE_CONTEXT_RE.search(content))
            )
            is_page = (
                "/pages/" in f"/{low_path}"
                or "/views/" in f"/{low_path}"
                or low_stem.endswith(("page", "view"))
            )
            is_hook = (
                "/hooks/" in f"/{low_path}"
                or bool(re.match(r"^use[A-Z]\w*$", stem))
            )
            is_component = (
                "/components/" in f"/{low_path}"
                or (ext in (".jsx", ".tsx") and (rel in react_map or bool(_REACT_EXPORT_COMPONENT_RE.search(content))))
            )
            is_route_mod = (
                "/routes/" in f"/{low_path}"
                or low_stem in ("routes", "router")
            )

            if is_context:
                providers = _REACT_PROVIDER_DEF_RE.findall(content)
                if not is_reachable:
                    _emit(
                        rel,
                        "unwired_context",
                        f"New context '{rel}' is not imported or reachable from the application entry point.",
                        f"Wrap the application root or relevant subtree with the context provider in {', '.join(related_fe[:2]) or 'App.jsx/main.jsx'}.",
                        related_fe or rev,
                    )
                elif providers:
                    provider_used = any(
                        re.search(rf"<\s*{re.escape(prov)}\b", other_content)
                        for prov in providers
                        for other_path, other_content in current_files.items()
                        if other_path != rel
                    )
                    if not provider_used:
                        _emit(
                            rel,
                            "unwired_provider",
                            f"Context provider ({', '.join(providers[:2])}) in '{rel}' is not rendered anywhere in the app.",
                            f"Render <{providers[0]}>...</{providers[0]}> around the consuming tree in {', '.join(related_fe[:2]) or 'App.jsx/main.jsx'}.",
                            related_fe or rev,
                        )
            elif is_page:
                if not is_reachable:
                    _emit(
                        rel,
                        "unwired_page",
                        f"New page '{rel}' is not reachable from the application entry point or router.",
                        f"Register or render '{stem}' in the existing router or root component ({', '.join(related_fe[:2]) or 'App.jsx'}).",
                        related_fe or rev,
                    )
            elif is_component:
                rel_low = rel.replace("\\", "/").lower()
                is_starter_ui_lib = any(
                    seg in rel_low
                    for seg in ("/components/gluestack/", "/components/reactbits/", "/components/ui/")
                )
                if not is_reachable and not is_starter_ui_lib:
                    _emit(
                        rel,
                        "unwired_component",
                        f"New component '{rel}' is not imported or reachable from the application entry point.",
                        f"Import and render '{stem}' in the appropriate parent component, page, or layout ({', '.join(related_fe[:2]) or 'App.jsx'}).",
                        related_fe or rev,
                    )
            elif is_hook:
                if not is_reachable:
                    _emit(
                        rel,
                        "unwired_hook",
                        f"New hook '{rel}' is not imported or used by any reachable module.",
                        f"Import and call '{stem}' in the component or module that needs it.",
                        related_fe or rev,
                    )
            elif is_route_mod:
                if not is_reachable:
                    _emit(
                        rel,
                        "unwired_route",
                        f"New route module '{rel}' is not imported by the application entry point.",
                        f"Mount '{rel}' in {', '.join(related_fe[:2]) or 'main.jsx/App.jsx'}.",
                        related_fe or rev,
                    )

        # --- BACKEND PYTHON (FastAPI / Flask) ---
        elif ext == ".py":
            router_vars = _FASTAPI_ROUTER_DEF_RE.findall(content)
            if router_vars:
                rev = imported_by.get(rel, [])
                def _is_router_included(importer_path: str) -> bool:
                    imp_src = current_files.get(importer_path, "")
                    inc_targets = _FASTAPI_INCLUDE_ROUTER_RE.findall(imp_src)
                    if not inc_targets:
                        return False
                    # Accept module.router / alias.router / direct router alias matching this file
                    expected_refs: set[str] = set()
                    try:
                        imp_tree = ast.parse(imp_src, filename=importer_path)
                    except SyntaxError:
                        return True
                    for node in ast.walk(imp_tree):
                        if not isinstance(node, ast.ImportFrom) or not node.module:
                            continue
                        mod_tail = node.module.rsplit(".", 1)[-1]
                        if mod_tail == stem:
                            for al in node.names:
                                local_name = al.asname or al.name
                                if al.name in router_vars:
                                    expected_refs.add(local_name)
                        elif node.module.endswith(".routers") or node.module.endswith(".routes") or node.module in ("routers", "routes", "app.routers", "app.routes"):
                            for al in node.names:
                                if al.name == stem:
                                    mod_alias = al.asname or al.name
                                    for rv in router_vars:
                                        expected_refs.add(f"{mod_alias}.{rv}")
                    if not expected_refs:
                        # Handle `import app.routers.auth as auth_mod` or non-standard package layout
                        for rv in router_vars:
                            expected_refs.add(f"{stem}.{rv}")
                            expected_refs.add(f"{stem}_router")
                    return any(
                        t in expected_refs or t.startswith(f"{stem}.")
                        for t in inc_targets
                    )

                included = any(_is_router_included(r) for r in rev) or _is_config_referenced(rel, current_files)
                reachable = rel in fastapi_reachable
                if not (included and (reachable or not fastapi_apps)):
                    _emit(
                        rel,
                        "unregistered_router",
                        f"New FastAPI router '{rel}' is not registered via include_router() from the FastAPI app.",
                        f"Import and register the router using app.include_router(...) in {', '.join(fastapi_apps[:2]) or 'main.py'}.",
                        fastapi_apps or rev,
                    )
                continue

            bp_vars = _FLASK_BP_DEF_RE.findall(content)
            if bp_vars:
                rev = imported_by.get(rel, [])
                registered = any(
                    _FLASK_REG_BP_RE.search(current_files.get(r, ""))
                    for r in rev
                ) or _is_config_referenced(rel, current_files)
                reachable = rel in flask_reachable
                if not (registered and (reachable or not flask_apps)):
                    _emit(
                        rel,
                        "unregistered_blueprint",
                        f"New Flask blueprint '{rel}' is not registered via register_blueprint() from the Flask app.",
                        f"Import and register the blueprint using app.register_blueprint(...) in {', '.join(flask_apps[:2]) or 'app.py'}.",
                        flask_apps or rev,
                    )

        # --- BACKEND JAVA (Spring Boot component scan) ---
        elif ext == ".java":
            if _SPRING_BEAN_RE.search(content) and spring_apps:
                pkg_m = _JAVA_PACKAGE_RE.search(content)
                bean_pkg = pkg_m.group(1) if pkg_m else ""
                covered = False
                for _, scan_pkgs in spring_apps:
                    for base_pkg in scan_pkgs:
                        if bean_pkg == base_pkg or bean_pkg.startswith(base_pkg + "."):
                            covered = True
                            break
                    if covered:
                        break
                if not covered:
                    app_files = [a for a, _ in spring_apps]
                    _emit(
                        rel,
                        "outside_component_scan",
                        f"Spring bean '{rel}' (package '{bean_pkg or 'default'}') is outside @SpringBootApplication component scan.",
                        "Move the class under the main application package or configure @ComponentScan.",
                        app_files,
                    )

    return warnings


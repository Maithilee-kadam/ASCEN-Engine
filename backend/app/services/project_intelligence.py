import ast
import fnmatch
import re
from pathlib import Path
from typing import Any, Optional

_JS_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".css", ".scss", ".json")
_JS_IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[\s\S]*?\s+from\s+)?|export\s+(?:[\s\S]*?\s+from\s+)?|require\s*\(\s*)["']([^"']+)["']"""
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

        # JS / TS / React frontend
        elif ext in (".js", ".jsx", ".ts", ".tsx", ".mjs"):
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
                key = (call["file"], ep["file"], ep["path"])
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

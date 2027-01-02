import ast
import io
import json
import re
import shutil
import uuid
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session
from app.agent.coding_classifier import classify_coding_request
from app.core.config import get_settings
from app.core.exceptions import ValidationError
from app.core.logging import logger
from app.database.models import FileRecord
from app.security.file_validation import resolve_user_storage_path, save_user_file

# Safe source & configuration file extensions allowed inside generated project bundles.
# Executables and host shell scripts (.sh, .bat, .cmd, .ps1, etc.) remain intentionally
# excluded for security and verified by path-security tests.
PROJECT_WRITABLE_EXTENSIONS: set[str] = {
    ".py", ".pyi", ".jsx", ".tsx", ".ts", ".js", ".mjs", ".cjs", ".mts", ".cts",
    ".vue", ".svelte", ".astro",
    ".css", ".scss", ".sass", ".less", ".html", ".json", ".jsonc",
    ".java", ".kt", ".kts", ".gradle", ".groovy", ".scala",
    ".swift", ".dart", ".go", ".rs", ".cs", ".csproj", ".sln",
    ".cpp", ".c", ".h", ".hpp", ".php", ".rb", ".lua", ".ex", ".exs", ".clj", ".zig", ".nim",
    ".xml", ".properties", ".toml", ".cfg", ".ini", ".conf", ".env", ".example",
    ".yml", ".yaml", ".sql", ".prisma", ".graphql", ".gql", ".proto",
    ".tf", ".hcl", ".lock", ".sum", ".mod",
    ".ipynb", ".r", ".md", ".markdown", ".rst", ".adoc", ".txt", ".csv", ".tsv", ".svg",
    ".gitignore", ".dockerignore", ".editorconfig", ".eslintrc", ".prettierrc", ".babelrc",
}

PROJECT_SPECIAL_FILENAMES: set[str] = {
    "Dockerfile",
    "Makefile",
    "Justfile",
    "Procfile",
    "Caddyfile",
    "Vagrantfile",
    "Pipfile",
    "Gemfile",
    "Rakefile",
    ".gitignore",
    ".env.example",
    ".dockerignore",
    ".editorconfig",
    ".eslintrc",
    ".prettierrc",
    ".babelrc",
    ".nvmrc",
    ".npmrc",
    ".python-version",
}

PROJECT_FORBIDDEN_EXTENSIONS: set[str] = {
    ".exe", ".bat", ".cmd", ".ps1", ".dll", ".so", ".dylib",
    ".jar", ".class", ".war", ".msi", ".scr", ".vbs", ".sh",
}

CDN_REACT_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"unpkg\.com/(?:react|react-dom|@babel|babel)", re.IGNORECASE),
    re.compile(r"cdn\.jsdelivr\.net/npm/(?:react|react-dom|@babel|babel)", re.IGNORECASE),
    re.compile(r"cdnjs\.cloudflare\.com/ajax/libs/(?:react|babel)", re.IGNORECASE),
    re.compile(r"esm\.sh/react", re.IGNORECASE),
    re.compile(r"text/babel", re.IGNORECASE),
]

PLACEHOLDER_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bTODO\b"),
    re.compile(r"\bFIXME\b"),
    re.compile(r"YOUR_CODE_HERE", re.IGNORECASE),
    re.compile(r"//\s*\.\.\.\s*(?:existing|rest|other|implement|add more)", re.IGNORECASE),
    re.compile(r"#\s*\.\.\.\s*(?:existing|rest|other|implement|add more)", re.IGNORECASE),
    re.compile(r"/\*\s*\.\.\.\s*\*/"),
]

_FILE_BLOCK_RE = re.compile(
    r"(?:^|\n)(?:===\s*FILE:\s*([^\n=]+?)\s*===|---\s*FILE:\s*([^\n-]+?)\s*---|File:\s*`?([A-Za-z0-9_.\-/]+(?:\.[A-Za-z0-9]+|Dockerfile|Makefile))`?\s*:?|#{2,4}\s*`?([A-Za-z0-9_.\-/]+?\.[A-Za-z0-9]+)`?\s*:?|\*\*`?([A-Za-z0-9_.\-/]+?\.[A-Za-z0-9]+)`?\*\*\s*:?)\s*\n```[a-zA-Z0-9_.-]*\s*\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)

_ALT_FILE_BLOCK_RE = re.compile(
    r"```[a-zA-Z0-9_.-]*\s+(?:file(?:name)?|path)=[\"']?([A-Za-z0-9_.\-/]+)[\"']?\s*\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)

_UNCLOSED_FALLBACK_RE = re.compile(
    r"(?:^|\n)(?:---\s*FILE:\s*([^\n-]+?)\s*---|File:\s*`?([A-Za-z0-9_.\-/]+?\.[A-Za-z0-9]+)`?\s*:?|#{2,4}\s*`?([A-Za-z0-9_.\-/]+?\.[A-Za-z0-9]+)`?\s*:?|\*\*`?([A-Za-z0-9_.\-/]+?\.[A-Za-z0-9]+)`?\*\*\s*:?)\s*\n```[a-zA-Z0-9_.-]*[ \t]*\r?\n",
    re.IGNORECASE,
)

_REL_IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[\s\S]*?\s+from\s+)?|export\s+(?:[\s\S]*?\s+from\s+)?)["'](\.[^"']+)["']"""
)


def _derive_slug(goal: str) -> str:
    stop = {
        "create", "build", "make", "develop", "generate", "scaffold", "implement",
        "design", "a", "an", "the", "simple", "complete", "full", "stack", "using",
        "with", "and", "for", "of", "in", "on", "to", "that", "app", "application",
        "project", "react", "vite", "nextjs", "vue", "angular", "spring", "boot",
        "fastapi", "flask", "django", "node", "express", "mysql", "postgresql",
        "postgres", "mongodb", "sqlite", "redis", "python", "java", "javascript",
        "typescript", "tailwind", "css",
    }
    words = [w for w in re.findall(r"[a-zA-Z0-9]+", (goal or "").lower()) if w not in stop and len(w) > 1]
    slug = "-".join(words[:4])
    return re.sub(r"-+", "-", slug).strip("-") or "generated-project"


def detect_project_stack(goal: str) -> dict[str, Any]:
    """Dynamically derives project stack, type, slug, and components from ANY user request."""
    intent = classify_coding_request(goal)
    slug = _derive_slug(goal)

    frontend = intent.frontend[0] if intent.frontend else None
    backend = intent.backend[0] if intent.backend else None
    # Detect databases independently from backend frameworks; NEVER silently default to Python/FastAPI!
    if not backend and "go" in intent.languages:
        backend = "go-http"
    elif not backend and "rust" in intent.languages and any(k in (goal or "").lower() for k in ("api", "server", "backend", "web", "http", "rest", "service", "full")):
        backend = "rust-web"
    elif not backend and intent.ai_ml and "python" in intent.languages:
        backend = "fastapi" if any(k in (goal or "").lower() for k in ("api", "app", "analyzer", "chatbot", "q&a", "web")) else None

    backend_unspecified = bool(not backend and intent.databases)
    has_frontend = bool(frontend)
    has_backend = bool(backend)
    is_spring = backend == "spring-boot"

    goal_low = (goal or "").lower()
    build_tool: Optional[str] = None
    build_tool_exclusive = False
    if is_spring or "gradle" in goal_low or "maven" in goal_low:
        wants_gradle = bool(re.search(r"\bgradle\b|\bbuild\.gradle\b", goal_low))
        wants_maven = bool(re.search(r"\bmaven\b|\bpom\.xml\b", goal_low))
        if wants_gradle and (not wants_maven or re.search(r"\bremove\s+pom\.xml\b|\bno\s+pom\.xml\b|\bgradle\s+only\b", goal_low)):
            build_tool = "gradle"
            build_tool_exclusive = bool(re.search(r"\bgradle\s+only\b|\bremove\s+pom\.xml\b|\bno\s+pom\.xml\b", goal_low))
        elif wants_maven and not wants_gradle:
            build_tool = "maven"
            build_tool_exclusive = bool(re.search(r"\bmaven\s+only\b", goal_low))

    return {
        "slug": slug,
        "category": intent.category,
        "languages": intent.languages,
        "frontend": frontend,
        "backend": backend,
        "databases": intent.databases,
        "ai_ml": intent.ai_ml,
        "build_tool": build_tool,
        "build_tool_exclusive": build_tool_exclusive,
        "has_frontend": has_frontend,
        "has_backend": has_backend,
        "backend_unspecified": backend_unspecified,
        "is_fullstack": has_frontend and has_backend,
        "is_spring_react": is_spring and frontend in ("react-vite", "nextjs"),
    }


_MODULE_STOPWORDS: set[str] = {
    "management", "system", "module", "modules", "page", "pages", "view", "views",
    "feature", "features", "functionality", "operation", "operations", "crud",
    "api", "apis", "rest", "backend", "frontend", "database", "db", "schema",
    "cors", "validation", "error", "handling", "routing", "router", "navigation",
    "layout", "dashboard", "responsive", "design", "ui", "ux", "styling", "css",
    "tailwind", "react", "vite", "spring", "boot", "java", "gradle", "maven",
    "next", "nextjs", "nuxt", "nuxtjs", "svelte", "sveltekit", "astro", "remix",
    "angular", "vue", "vuejs", "gatsby", "nestjs", "laravel", "rails", "golang",
    "rust", "webpack", "esbuild", "babel", "eslint", "prettier", "prisma",
    "drizzle", "zod", "lucide", "framer", "motion", "memory", "localstorage",
    "sessionstorage", "client", "server", "interactive", "consistent", "props",
    "prop", "state", "states", "inline", "redirect", "redirects", "matching",
    "match", "zero", "every", "keep", "across",
    "postgresql", "postgres", "mysql", "mongodb", "sqlite", "redis", "fastapi",
    "django", "flask", "express", "node", "python", "typescript", "javascript",
    "complete", "full", "stack", "clean", "modular", "folder", "structure", "code",
    "zip", "verify", "verification", "testing", "tests", "unit", "integration",
    "setup", "readme", "documentation", "docs", "project", "app", "application",
    "website", "portal", "service", "services", "controller", "controllers",
    "repository", "repositories", "entity", "entities", "model", "models",
    "dto", "dtos", "layer", "layers", "architecture", "component", "components",
    "pom", "xml", "file", "files", "source", "endpoint", "endpoints", "route", "routes",
    "relationship", "relationships", "dependency", "dependencies", "data", "persist",
    "existing", "placeholder", "dummy", "real", "working", "proper", "actual",
    "login", "logout", "registration", "auth", "authentication", "authorization", "search",
    "filter", "sorting", "pagination", "export", "import", "upload", "download",
    "docker", "env", "config", "configuration", "axios", "http", "json", "and",
    "the", "with", "for", "from", "all", "new", "use", "using", "include",
    "implement", "add", "create", "build", "generate", "remove", "replace",
    "connect", "configure", "maintain", "update", "preserve", "provide",
    "etc", "more", "other", "basic", "advanced", "modern", "simple", "user", "users",
    "separate", "empty", "mock", "duplicate", "required", "skip", "ensure",
    "password", "hashing", "hash", "bcrypt", "argon2", "pbkdf2", "scrypt",
    "encryption", "encrypt", "input", "inputs", "jwt", "token", "tokens",
    "session", "sessions", "csrf", "xss", "rbac", "oauth", "secure", "security",
    "protected", "private", "middleware", "logging", "logger", "caching", "cache",
    "rate", "limiting", "limiter", "throttle", "throttling", "persistence",
    "migration", "migrations", "sanitize", "sanitization", "refresh",
    "cookie", "cookies", "swagger", "openapi", "healthcheck", "monitoring",
    "metrics", "seeding",
    "planned", "approved", "blueprint", "requirements", "additional", "edits",
    "styling", "accent", "color", "primary", "tokens", "records", "record",
    "tracking", "history", "calculation", "summary", "overview", "analytics",
    "statistics", "statistic", "stats", "list", "lists", "detail", "details",
    "info", "information", "manager", "panel", "section", "screen", "tool",
    "submit", "status", "button", "buttons", "dropdown", "checkbox", "toggle",
    "placeholder", "tooltip", "spinner", "loading", "chip", "chips", "badge", "quality", "rule", "rules",
    "confirm", "forgot", "remember", "welcome",
    "aesthetic", "aesthetics", "typography", "font", "fonts", "typeface",
    "micro", "interaction", "interactions", "microinteraction", "microinteractions",
    "tabbed", "interface", "interfaces", "action", "actions", "palette",
    "gradient", "gradients", "spacing", "hierarchy", "visual", "visuals",
    "polish", "polished", "animation", "animations", "transition", "transitions",
    "hover", "appearance", "glassmorphism", "neumorphism", "accessibility", "a11y",
    "indicator", "indicators", "switcher", "shortcut", "shortcuts",
}

_CROSS_CUTTING_CAPABILITY_RE = re.compile(
    r"\b(?:"
    r"password\s+(?:hash(?:ing)?|encrypt(?:ion)?|polic(?:y|ies)|strength|storage|salting)|"
    r"(?:input|form|data|request|schema|payload|server[- ]side|client[- ]side)\s+validation|"
    r"role[- ]based\s+access(?:\s+control)?|access\s+control|rate\s+limit(?:ing|er)?|"
    r"session\s+(?:management|handling|timeout|expiry|storage)|"
    r"token\s+(?:refresh|management|rotation|validation|verification)|"
    r"error\s+handling|exception\s+handling|logging\s+and\s+monitoring|"
    r"dark\s+mode|light\s+mode|theme\s+toggle|responsive\s+(?:ui|design|layout)|"
    r"secure\s+(?:headers?|cookies?|storage|coding|endpoints?)|"
    r"api\s+(?:documentation|docs|versioning)|unit\s+test(?:ing|s)?|integration\s+test(?:ing|s)?|"
    r"micro[\s-]?interactions?|tabbed\s+interface|color\s+palette|visual\s+hierarchy|"
    r"empty\s+states?|command\s+palette|hover\s+(?:effects?|states?|actions?|transitions?)|"
    r"width\s+transitions?"
    r")\b",
    re.IGNORECASE,
)

_NON_MODULE_SECTION_RE = re.compile(
    r"^\s*(?:#{1,4}\s*)?(?:"
    r"design\s+(?:system|guidelines?|tokens?|language|specs?|requirements?|style)|"
    r"visual\s+(?:design|style|hierarchy|guidelines?)|"
    r"ui\s*/\s*ux(?:\s+(?:guidelines?|requirements?|design|polish))?|"
    r"styling(?:\s+requirements?)?|typography|aesthetics?|color\s+palette|"
    r"polish(?:\s+requirements?)?|(?:backend|frontend|ui|code)?\s*quality(?:\s+requirements?)?|"
    r"non[\s-]?functional\s+requirements?|technical\s+requirements?|"
    r"accessibility(?:\s+requirements?)?|constraints?|guidelines?|rules?|"
    r"tech(?:nology)?\s+stack|animations?\s*(?:&|and)\s*motion"
    r")\s*:?\s*$",
    re.IGNORECASE,
)

# Backend/security/cross-cutting tokens that must NEVER be demanded in frontend required_files
_BACKEND_OR_CROSS_CUTTING_MODULE_TOKENS: frozenset[str] = frozenset({
    "password", "hashing", "hash", "bcrypt", "argon2", "pbkdf2", "scrypt",
    "encryption", "encrypt", "input", "validation", "cors", "csrf", "xss",
    "jwt", "token", "session", "middleware", "logging", "logger", "cache",
    "caching", "rate", "limiter", "throttle", "migration", "persistence",
    "security", "secure", "rbac", "oauth", "sanitize", "cookie", "healthcheck",
    "swagger", "openapi", "monitoring", "metric", "seed",
})

# Pure client-side UI widgets/features that must be present on the frontend (when applicable)
# but must NEVER be demanded as standalone backend required_files or CRUD controllers.
_FRONTEND_ONLY_MODULE_TOKENS: frozenset[str] = frozenset({
    "timer", "countdown", "stopwatch", "clock", "modal", "sidebar", "navbar",
    "header", "footer", "tooltip", "carousel", "slider", "breadcrumb", "stepper",
    "toast", "snackbar", "loader", "spinner", "skeleton", "theme", "darkmode",
    "lightmode", "accordion", "dropdown", "banner", "hero", "progressbar",
    "widget", "animation", "calculator", "chart", "graph", "datepicker",
    "button", "submit", "checkbox", "toggle", "tab", "tabs", "card", "badge",
    "avatar", "icon", "dialog", "popover", "drawer", "input", "textarea",
    "select", "switch",
    # gluestack-ui / React Bits starter primitive names
    "formcont", "formcontrol", "formcontrollabel", "formcontrollabeltext",
    "formcontrolerror", "formcontrolerrortext", "formcontrolhelper",
    "formcontrolhelpertext", "vstack", "hstack", "badgetext", "alerttext",
    "buttontext", "inputfield", "progressfilledtrack", "spotlightcard",
    "blurtext", "animatedtext", "statcard",
})

_UI_PRIMITIVE_PHRASE_RE = re.compile(
    r"\b(?:"
    r"(?:submit|login|register|signup|primary|secondary|reset|cancel|toggle|show/hide)\s+buttons?|"
    r"(?:email|password|confirm\s+password|full\s+name|name|username|search)\s+(?:input|field)s?|"
    r"(?:remember\s+me|terms|agree)\s+checkbox(?:es)?|"
    r"(?:forgot\s+password|reset\s+password)\s+links?|"
    r"toggle\s*/?\s*tabs?|tab\s+switcher|"
    r"tech(?:nology)?\s+stack"
    r")\b",
    re.IGNORECASE,
)

# Leading adjectives/qualifiers that describe *how* a module behaves rather than the domain entity.
# When a module phrase has a non-modifier word (e.g. "multiple-choice exams"), skip these so the
# extracted token is the real domain noun ("exam") instead of the modifier ("multiple").
_MODULE_MODIFIER_WORDS: frozenset[str] = frozenset({
    "multiple", "choice", "single", "double", "auto", "automatic", "automated",
    "manual", "online", "offline", "realtime", "real", "time", "interactive",
    "dynamic", "static", "smart", "digital", "virtual", "instant", "timed",
    "scheduled", "quick", "easy", "fast", "bulk", "batch", "custom", "general",
    "detailed", "comprehensive", "full", "partial", "primary", "secondary",
    "local", "remote", "global", "multi", "rich", "live",
})


def _singularize_module_word(word: str) -> str:
    w = (word or "").strip().lower()
    if len(w) <= 3:
        return w
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith(("ses", "xes", "ches", "shes")) and len(w) > 4:
        return w[:-2]
    if w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def _pick_module_token(words: list[str]) -> str:
    """Chooses the best singularized domain token from a module phrase's words."""
    cleaned = [w.strip().lower() for w in (words or []) if w and len(w.strip()) >= 2]
    if not cleaned:
        return ""
    domain_words = [
        w for w in cleaned
        if w not in _MODULE_MODIFIER_WORDS and w not in _MODULE_STOPWORDS
    ]
    chosen = domain_words[0] if domain_words else cleaned[0]
    return _singularize_module_word(chosen)


def _module_match_tokens(label: str, token: str) -> list[str]:
    """Returns tight path-matching tokens for a module, covering multi-word nouns & modifier tokens.

    Example:
    - ``("Multiple Choice Exams", "multiple")`` -> ``["exam"]``
    - ``("Student Enrollment", "student")`` -> ``["student", "enrollment"]``
    - ``("Medical Records", "medical")`` -> ``["medical"]`` (``records`` is generic/stopword)
    """
    candidates: list[str] = []
    clean_tok = _singularize_module_word(token)
    if clean_tok and clean_tok not in _MODULE_MODIFIER_WORDS and clean_tok not in _MODULE_STOPWORDS:
        candidates.append(clean_tok)
    label_words = [w for w in re.findall(r"[A-Za-z0-9]+", (label or "").lower()) if len(w) >= 3]
    for w in label_words:
        if w in _MODULE_MODIFIER_WORDS or w in _MODULE_STOPWORDS:
            continue
        sw = _singularize_module_word(w)
        if len(sw) >= 3 and sw not in _MODULE_MODIFIER_WORDS and sw not in _MODULE_STOPWORDS and sw not in candidates:
            candidates.append(sw)
    if candidates:
        return candidates
    return [clean_tok] if clean_tok else []


ALLOWED_AUTH_CAPABILITIES: tuple[str, ...] = (
    "auth.login",
    "auth.register",
    "auth.password_hashing",
    "auth.protected_routes",
)
ALLOWED_CRUD_OPERATIONS: tuple[str, ...] = ("create", "read", "update", "delete")


class ModuleRequirement(BaseModel):
    """Schema-validated domain module extracted from a user project prompt."""

    label: str
    token: str
    crud_operations: list[Literal["create", "read", "update", "delete"]] = Field(default_factory=list)
    source: Literal["explicit", "prose", "inferred", "llm"] = "explicit"

    @field_validator("token")
    @classmethod
    def _clean_token(cls, value: str) -> str:
        tok = re.sub(r"[^a-z0-9_]", "", (value or "").strip().lower())
        if len(tok) < 2:
            raise ValueError(f"Module token too short: {value!r}")
        return tok

    @field_validator("label")
    @classmethod
    def _clean_label(cls, value: str) -> str:
        lbl = " ".join((value or "").strip().split())
        if not lbl:
            raise ValueError("Module label cannot be empty.")
        return lbl[:80]

    @field_validator("crud_operations")
    @classmethod
    def _dedup_crud(cls, value: list[str]) -> list[str]:
        seen: list[str] = []
        for op in value or []:
            low = str(op).strip().lower()
            if low in ALLOWED_CRUD_OPERATIONS and low not in seen:
                seen.append(low)
        return seen


class ProjectRequirements(BaseModel):
    """Structured, schema-validated requirements extracted from any project prompt."""

    modules: list[ModuleRequirement] = Field(default_factory=list)
    pages: list[str] = Field(default_factory=list)
    features: list[str] = Field(default_factory=list)
    crud_operations: dict[str, list[Literal["create", "read", "update", "delete"]]] = Field(default_factory=dict)
    auth_capabilities: list[Literal["auth.login", "auth.register", "auth.password_hashing", "auth.protected_routes"]] = Field(default_factory=list)
    ui_requirements: list[str] = Field(default_factory=list)
    backend_requirements: list[str] = Field(default_factory=list)
    database_requirements: list[str] = Field(default_factory=list)
    is_ambiguous: bool = False
    valid: bool = True
    validation_issues: list[str] = Field(default_factory=list)
    extraction_source: Literal["deterministic", "llm_structured", "hybrid"] = "deterministic"

    @field_validator("pages", "features", "ui_requirements", "backend_requirements", "database_requirements")
    @classmethod
    def _dedup_str_list(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for item in value or []:
            cleaned = " ".join(str(item or "").strip().split())
            key = cleaned.lower()
            if cleaned and key not in seen:
                seen.add(key)
                out.append(cleaned[:100])
        return out[:32]

    @field_validator("auth_capabilities")
    @classmethod
    def _dedup_auth(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for item in value or []:
            s = str(item or "").strip().lower()
            if s in ALLOWED_AUTH_CAPABILITIES and s not in out:
                out.append(s)
        return out

    def module_tokens(self) -> list[str]:
        return [m.token for m in self.modules]

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump()

    def format_for_prompt(self) -> str:
        lines: list[str] = ["STRUCTURED REQUIREMENTS (implement ALL items below — do NOT omit any):"]
        if self.modules:
            mod_bits = []
            for m in self.modules:
                ops = f" [{', '.join(m.crud_operations)}]" if m.crud_operations else ""
                mod_bits.append(f"{m.label} ({m.token}){ops}")
            lines.append("- Modules: " + "; ".join(mod_bits))
        if self.pages:
            lines.append("- Pages: " + ", ".join(self.pages))
        if self.features:
            lines.append("- Features: " + ", ".join(self.features))
        if self.auth_capabilities:
            lines.append("- Auth capabilities: " + ", ".join(self.auth_capabilities))
        if self.ui_requirements:
            lines.append("- UI requirements: " + ", ".join(self.ui_requirements))
        if self.backend_requirements:
            lines.append("- Backend requirements: " + ", ".join(self.backend_requirements))
        if self.database_requirements:
            lines.append("- Database requirements: " + ", ".join(self.database_requirements))
        return "\n".join(lines)


def _normalize_prompt_typos(text: str) -> str:
    """Normalizes common informal typos in natural-language project prompts without hardcoding project names."""
    out = text or ""
    out = re.sub(r"\b(?:beeding|bedding|biding)\b", "bidding", out, flags=re.IGNORECASE)
    out = re.sub(r"\btarffic\b", "traffic", out, flags=re.IGNORECASE)
    out = re.sub(r"\bcome\s+home\b", "home", out, flags=re.IGNORECASE)
    out = re.sub(
        r"\b((?:home|dashboard|services?|about|contact|login|register|auctions?|listings?)(?:\s+(?:and|or|,)\s+|\s+)+)session\b",
        r"\1section",
        out,
        flags=re.IGNORECASE,
    )
    return out


_PAGE_CANONICAL_MAP: dict[str, str] = {
    "home": "home",
    "landing": "home",
    "dashboard": "dashboard",
    "service": "services",
    "services": "services",
    "about": "about",
    "contact": "contact",
    "login": "login",
    "signin": "login",
    "register": "register",
    "registration": "register",
    "signup": "register",
    "profile": "profile",
    "settings": "settings",
    "listing": "listings",
    "listings": "listings",
    "catalog": "catalog",
    "inventory": "inventory",
    "auction": "auctions",
    "auctions": "auctions",
    "bidding": "bidding",
}

_PAGE_NAV_WORDS = set(_PAGE_CANONICAL_MAP.keys())


def _extract_pages_from_text(norm_text: str) -> list[str]:
    pages: list[str] = []
    seen: set[str] = set()

    def _add(p: str) -> None:
        canon = _PAGE_CANONICAL_MAP.get(p.strip().lower(), "")
        if canon and canon not in seen:
            seen.add(canon)
            pages.append(canon)

    # 1. Navbar / menu / tabs / pages / routes clauses (handles space-separated or comma-separated lists)
    clause_patterns = [
        r"\b(?:navbar|nav\s*bar|navigation|menu|tabs|pages?|routes?|screens?|views?)\s+(?:with|containing|including|having|:)\s+([^\n.;]{3,160})",
        r"\b(?:with|containing|including)\s+(?:a\s+)?(?:[\w-]+\s+){0,3}(?:navbar|nav\s*bar|menu)\s+(?:with|for|of)\s+([^\n.;]{3,160})",
    ]
    for pat in clause_patterns:
        for m in re.finditer(pat, norm_text, re.IGNORECASE):
            clause = m.group(1)
            for tok in re.findall(r"[A-Za-z]+", clause.lower()):
                if tok in _PAGE_NAV_WORDS:
                    _add(tok)

    # 2. Explicit "<name> page/section/view/screen/tab" mentions anywhere in prose
    for m in re.finditer(
        r"\b(home|landing|dashboard|services?|about|contact|login|sign\s*in|register|registration|sign\s*up|profile|settings|listings?|catalog|inventory|auctions?|bidding)\s+(?:page|section|view|screen|tab|panel)\b",
        norm_text,
        re.IGNORECASE,
    ):
        raw = re.sub(r"\s+", "", m.group(1).lower())
        _add(raw)

    # 3. Standalone well-known page tokens appearing in "home dashboard service about and contact" sequences
    for m in re.finditer(
        r"\b(?:home|dashboard|services?|about|contact)(?:\s*(?:,|and|&|\s)\s*(?:home|dashboard|services?|about|contact)){2,}\b",
        norm_text,
        re.IGNORECASE,
    ):
        for tok in re.findall(r"[A-Za-z]+", m.group(0).lower()):
            if tok in _PAGE_NAV_WORDS:
                _add(tok)

    return pages


def _extract_auth_capabilities(norm_text: str, has_backend: bool) -> list[str]:
    low = norm_text.lower()
    caps: list[str] = []

    no_register = bool(re.search(
        r"\b(?:without|no|exclude|excluding|skip|omit)\s+(?:(?:user|patient|backend|external|remote|custom|or|and|any|built-in)\s+){0,4}(?:registrations?|register(?:ing)?|sign[\s-]?ups?)\b|\blogin[\s-]+only\b",
        low,
    ))
    no_login = bool(re.search(
        r"\b(?:without|no|exclude|excluding|skip|omit)\s+(?:(?:user|patient|backend|external|remote|custom|or|and|any|built-in)\s+){0,4}(?:login|log[\s-]?in|sign[\s-]?in|auth(?:entication)?)\b"
        r"|\b(?:login|auth(?:entication)?)\s+(?:is\s+)?not\s+(?:required|needed)\b",
        low,
    ))

    has_login = (not no_login) and bool(re.search(
        r"\b(?:login|log[\s-]?in|sign[\s-]?in|signin|auth(?:entication)?)\b",
        low,
    ))
    has_register = (not no_register) and bool(re.search(
        r"\b(?:register|registration|sign[\s-]?up|signup|create\s+(?:an?\s+)?account)\b",
        low,
    ))
    has_hashing = bool(re.search(
        r"\b(?:password\s+hash(?:ing)?|hash(?:ed|ing)?\s+password|bcrypt|argon2|pbkdf2|scrypt|secure\s+password)\b",
        low,
    ))
    has_protected = bool(re.search(
        r"\b(?:protected\s+(?:\w+\s+)?routes?|private\s+(?:\w+\s+)?routes?|route\s+guards?|auth\s+guards?|authorization|rbac|role[\s-]based|access\s+control|jwt|bearer\s+token|authenticated\s+(?:routes?|endpoints?|only))\b",
        low,
    ))

    if has_login:
        caps.append("auth.login")
    if has_register:
        caps.append("auth.register")
    if has_hashing or (has_backend and has_login and has_register and re.search(r"\b(?:secure|security|validation|persist(?:ence)?)\b", low)):
        caps.append("auth.password_hashing")
    if has_protected or (has_backend and has_login and re.search(r"\b(?:admin\s+dashboard|authorization|role)\b", low)):
        caps.append("auth.protected_routes")
    return caps


def _extract_crud_ops_from_phrase(text: str) -> list[str]:
    low = (text or "").lower()
    if re.search(r"\b(?:complete|full)\s+crud\b|\bcrud\b", low):
        return ["create", "read", "update", "delete"]
    ops: list[str] = []
    if re.search(r"\b(?:create|add|new|insert|book|booking|schedule|submit|post|register|place)\b", low):
        ops.append("create")
    if re.search(r"\b(?:read|view|list|browse|display|show|get|fetch|search|track|history|view\s+all)\b", low):
        ops.append("read")
    if re.search(r"\b(?:update|edit|modify|change|reschedule|mark\s+paid|patch|put)\b", low):
        ops.append("update")
    if re.search(r"\b(?:delete|remove|cancel|destroy)\b", low):
        ops.append("delete")
    return ops


def _extract_domain_features(norm_text: str) -> list[str]:
    low = norm_text.lower()
    feature_rules: list[tuple[str, str]] = [
        ("live bidding", r"\b(?:live|real[\s-]?time|online)\s+bidding\b|\bcar\s+bidding\b|\bbidding\s+(?:system|platform|engine|services?|rooms?|auctions?)\b|\bplace\s+bids?\b"),
        ("vehicle inspection", r"\b(?:vehicle|car|auto)\s+inspection\b|\bsurvey\s+team\b|\binspection\s+team\b|\bvehicle\s+survey\b|\binspection\s+services?\b"),
        ("car listings", r"\bused\s+cars?\b|\bcar\s+listings?\b|\bvehicle\s+listings?\b|\bcar\s+catalog\b|\bcar\s+inventory\b|\btraffic\s+with\s+cars?\b|\bshowcase\s+cars?\b"),
        ("system tour", r"\b(?:complete|full|guided|system)\s+tour\b|\btour\s+of\s+(?:the\s+)?system\b"),
        ("statistics", r"\b(?:statistics|analytics|metrics|kpi|summary\s+cards?|charts?)\b"),
        ("search and filter", r"\bsearch\b|\bfilter(?:ing)?\b"),
        ("pagination", r"\bpaginat(?:e|ion)\b"),
        ("payment tracking", r"\bpayment\s+(?:records?|tracking|status|history|processing)\b|\binvoices?\b"),
        ("appointment scheduling", r"\bappointment\s+(?:booking|scheduling)\b|\bbook\s+(?:an?\s+)?appointment\b"),
        ("medical records", r"\bmedical\s+records?\b|\bpatient\s+history\b|\bdiagnosis\b"),
    ]
    found: list[str] = []
    for name, pat in feature_rules:
        if re.search(pat, low):
            found.append(name)
    return found


def _extract_ui_requirements(norm_text: str, stack: dict[str, Any]) -> list[str]:
    low = norm_text.lower()
    out: list[str] = []
    fe = stack.get("frontend")
    if fe:
        out.append(str(fe))
    ui_rules: list[tuple[str, str]] = [
        ("classical liquid navbar", r"\bclassical\s+liquid\s+nav(?:bar)?\b"),
        ("liquid navbar", r"\bliquid\s+nav(?:bar)?\b"),
        ("navbar", r"\bnav\s*bar\b|\bnavigation\b"),
        ("responsive design", r"\bresponsive\b|\bmobile[\s-]?friendly\b"),
        ("tailwind css", r"\btailwind\b"),
        ("css styling", r"\bcss\b|\bstyling\b|\battractive\s+ui\b|\bmodern\s+ui\b"),
        ("react router", r"\breact\s+router\b|\brouting\b"),
        ("forms", r"\bforms?\b"),
        ("tables", r"\btables?\b"),
        ("charts", r"\bcharts?\b|\bgraphs?\b"),
        ("dark mode", r"\bdark\s+mode\b|\btheme\s+toggle\b"),
        ("api integration", r"\bapi\s+integration\b|\baxios\b|\bfetch\s+api\b"),
    ]
    for label, pat in ui_rules:
        if re.search(pat, low):
            if label == "liquid navbar" and "classical liquid navbar" in out:
                continue
            if label == "navbar" and any("navbar" in x for x in out):
                continue
            out.append(label)
    return out


def _extract_backend_requirements(norm_text: str, stack: dict[str, Any]) -> list[str]:
    low = norm_text.lower()
    out: list[str] = []
    be = stack.get("backend")
    if be:
        out.append(str(be))
    if stack.get("build_tool"):
        bt = str(stack["build_tool"])
        if stack.get("build_tool_exclusive"):
            bt += " (only)"
        out.append(bt)
    be_rules: list[tuple[str, str]] = [
        ("separate backend folder", r"\bseparate\s+(?:frontend\s+and\s+backend|backend)\b"),
        ("rest api", r"\brest\s*(?:ful)?\s*api\b|\bapi\s+endpoints?\b"),
        ("entities", r"\bentit(?:y|ies)\b|\bmodels?\b"),
        ("repositories", r"\brepositor(?:y|ies)\b"),
        ("services", r"\bservices?\b"),
        ("controllers", r"\bcontrollers?\b"),
        ("dtos", r"\bdto(?:s)?\b"),
        ("input validation", r"\bvalidation\b|\bvalidate\b"),
        ("cors", r"\bcors\b"),
        ("error handling", r"\berror\s+handling\b|\bexception\s+handling\b"),
    ]
    for label, pat in be_rules:
        if re.search(pat, low):
            out.append(label)
    return out


def _extract_database_requirements(norm_text: str, stack: dict[str, Any]) -> list[str]:
    low = norm_text.lower()
    out: list[str] = [str(db) for db in (stack.get("databases") or [])]
    db_rules: list[tuple[str, str]] = [
        ("persistence", r"\bpersist(?:ence|ent|ed)?\b"),
        ("entity relationships", r"\brelationships?\b|\bforeign\s+keys?\b"),
        ("schema", r"\bschema\b"),
        ("migrations", r"\bmigrations?\b"),
    ]
    for label, pat in db_rules:
        if re.search(pat, low):
            out.append(label)
    return out


def _extract_inline_feature_clause(text: str, start: int, max_len: int = 320) -> str:
    """Reads an inline feature clause starting at ``start`` without stopping on punctuation inside ``(...)``."""
    depth = 0
    end = min(len(text), start + max_len)
    i = start
    while i < end:
        ch = text[i]
        if ch == "\n":
            break
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif depth == 0 and ch in ".;:":
            break
        i += 1
    return text[start:i]


def _split_top_level_clause_with_seps(clause: str) -> list[tuple[str, str]]:
    """Splits a clause on commas and standalone ``and`` outside parentheses, recording each delimiter.

    Returns ``(preceding_separator, segment)`` pairs where ``preceding_separator`` is
    ``""`` for the first segment, ``","`` for comma-separated items, or ``"and"`` for
    bare conjunctions (no preceding comma).
    """
    parts: list[tuple[str, str]] = []
    buf: list[str] = []
    prev_sep = ""
    depth = 0
    n = len(clause)
    i = 0
    while i < n:
        ch = clause[i]
        if ch == "(":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")" and depth > 0:
            depth -= 1
            buf.append(ch)
            i += 1
            continue
        if depth == 0:
            if ch == ",":
                parts.append((prev_sep, "".join(buf)))
                buf = []
                prev_sep = ","
                i += 1
                continue
            m_and = re.match(r"\band\b", clause[i:], re.IGNORECASE)
            if m_and and (i == 0 or not clause[i - 1].isalnum()):
                seg = "".join(buf)
                parts.append((prev_sep, seg))
                buf = []
                # Preserve "," if this was an Oxford-comma ", and"
                prev_sep = "," if prev_sep == "," and not seg.strip() else "and"
                i += m_and.end()
                continue
        buf.append(ch)
        i += 1
    if buf or prev_sep:
        parts.append((prev_sep, "".join(buf)))
    return parts


def _split_top_level_clause(clause: str) -> list[str]:
    """Splits a clause on commas and standalone ``and`` only outside parentheses."""
    return [seg for _, seg in _split_top_level_clause_with_seps(clause)]


_EXPLICIT_MODULE_SIGNAL_RE = re.compile(
    r"\b(?:management|system|module|crud|records?|billing|dashboard|auth(?:entication)?|login|registration|register)\b",
    re.IGNORECASE,
)
_PREPOSITIONAL_CLAUSE_RE = re.compile(
    r"\b(?:for|with|using|featuring|when|that|which|where|into|across)\b",
    re.IGNORECASE,
)


def _extract_list_modules_with_crud(goal: str) -> tuple[list[ModuleRequirement], dict[str, list[str]]]:
    """Extracts explicit domain modules from bullets, numbered lists, and Include/Implement clauses."""
    text = (goal or "").strip()
    if not text:
        return [], {}

    raw_candidates: list[str] = []

    # 1 & 2. Line-aware scan of bullet/dash and numbered list items so non-module
    # sections (e.g. "Design System:", "Polish Requirements:", "Styling:") do not
    # leak design attributes ("Aesthetic", "Typography", "Micro-interactions") as modules.
    in_non_module_section = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # Numbered list items (e.g. "1. Admin dashboard with statistics.", "2. Projects Explorer")
        m_num = re.match(r"^\d+[.)]\s*([A-Za-z][A-Za-z0-9 &/()-]{1,80}?)(?=\s*(?:[.;:]|$))", line)
        if m_num:
            item = m_num.group(1).strip()
            in_non_module_section = bool(_NON_MODULE_SECTION_RE.match(item))
            if in_non_module_section:
                continue
            if re.match(r"^(?:use|create|configure|implement|add|replace|connect|maintain|remove|ensure|do\s+not|first|after)\b", item, re.IGNORECASE):
                continue
            raw_candidates.append(item)
            continue
        # Bullet / dash list items (e.g. "- Patient Management", "- Medical Records.")
        m_bul = re.match(r"^[-*•]\s*([A-Za-z][A-Za-z0-9 &/()-]{1,80}?)(?=\s*(?:[.;:]|$))", line)
        if m_bul:
            if not in_non_module_section:
                raw_candidates.append(m_bul.group(1).strip())
            continue
        # Check section headings (markdown heading or short line ending with ":")
        if line.startswith("#") or (len(line) <= 64 and line.endswith(":")):
            in_non_module_section = bool(_NON_MODULE_SECTION_RE.match(line))

    # 3. Inline "Include ..." / "Implement ..." / "Modules: ..." feature lists
    # Keep parenthesized field lists attached (e.g. "CRUD for tasks (title, description, status: todo/done)")
    # so field names are never mis-parsed as standalone domain modules, and ignore bare trailing
    # conjunction nouns attached to a prepositional modifier (e.g. "modal for quick navigation and actions").
    for m in re.finditer(
        r"\b(?:include|including|implement(?:\s+all\s+requested\s+modules)?|modules?\s*:)[ \t]+",
        text,
        re.IGNORECASE,
    ):
        clause = _extract_inline_feature_clause(text, m.end())
        if len(clause.strip()) < 4:
            continue
        prev_no_paren = ""
        for idx, (sep, part) in enumerate(_split_top_level_clause_with_seps(clause)):
            cleaned = part.strip(" .:-;")
            no_paren_cur = re.sub(r"\([^)]*\)", " ", cleaned).strip()
            if (
                idx > 0
                and sep == "and"
                and _PREPOSITIONAL_CLAUSE_RE.search(prev_no_paren)
                and not _EXPLICIT_MODULE_SIGNAL_RE.search(no_paren_cur)
                and not cleaned.endswith(")")
            ):
                prev_no_paren = f"{prev_no_paren} and {no_paren_cur}"
                continue
            prev_no_paren = no_paren_cur
            if 2 <= len(cleaned) <= 120:
                raw_candidates.append(cleaned)

    modules: list[ModuleRequirement] = []
    crud_map: dict[str, list[str]] = {}
    seen_tokens: set[str] = set()
    _qualifier_words = {
        "admin", "administrator", "statistics", "statistic", "stats", "booking",
        "payments", "payment", "analytics", "overview", "summary", "panel",
    }
    for cand in raw_candidates:
        no_paren = re.sub(r"\([^)]*\)", " ", cand).strip(" .;:-")
        if not no_paren:
            continue
        line_crud = _extract_crud_ops_from_phrase(cand)

        if re.search(
            r"\b(?:auth(?:entication)?|login|sign[\s-]?in|sign[\s-]?up|registration|register)\b",
            no_paren,
            re.IGNORECASE,
        ):
            if "auth" not in seen_tokens:
                seen_tokens.add("auth")
                modules.append(ModuleRequirement(label="Authentication", token="auth", crud_operations=[], source="explicit"))
            continue

        if re.search(r"\bdashboard\b", no_paren, re.IGNORECASE):
            if "dashboard" not in seen_tokens:
                seen_tokens.add("dashboard")
                modules.append(ModuleRequirement(label="Dashboard", token="dashboard", crud_operations=["read"], source="explicit"))
                crud_map["dashboard"] = ["read"]
            continue

        # Skip cross-cutting security/technical capabilities (e.g. "password hashing",
        # "input validation", "rate limiting") — they are tracked via auth_capabilities /
        # backend_requirements / ui_requirements, NOT as separate full-stack domain modules.
        if _CROSS_CUTTING_CAPABILITY_RE.search(no_paren) or _UI_PRIMITIVE_PHRASE_RE.search(no_paren):
            continue

        stripped = re.sub(
            r"\s+\b(?:with|including|featuring|using|to\s+(?:only\s+)?|allowing|supporting|where)\b.*$",
            "",
            no_paren,
            flags=re.IGNORECASE,
        ).strip(" .;:-")
        stripped = re.sub(
            r"^(?:full\s+|complete\s+)?crud\s+(?:for|of|on)\s+",
            "",
            stripped,
            flags=re.IGNORECASE,
        ).strip(" .;:-")
        if len(stripped.split()) > 4:
            continue
        words = [
            w for w in re.findall(r"[A-Za-z]+", stripped.lower())
            if w not in _MODULE_STOPWORDS and len(w) >= 3
        ]
        if len(words) > 1:
            core_words = [words[0]] + [w for w in words[1:] if w not in _qualifier_words]
        else:
            core_words = words
        if not core_words or len(core_words) > 3:
            continue
        is_mgmt = bool(re.search(r"\bmanagement\b|\brecords?\b|\bbilling\b|\bpharmacy\b|\blaboratory\b|\bstaff\b", stripped, re.IGNORECASE))
        if not is_mgmt and len(stripped.split()) > 2:
            continue
        token = _pick_module_token(core_words)
        if len(token) < 3 or token in seen_tokens:
            continue
        label = " ".join(w.capitalize() for w in core_words)
        seen_tokens.add(token)
        if not line_crud and is_mgmt and not re.search(r"\bread[\s-]?only\b", cand, re.IGNORECASE):
            line_crud = ["create", "read", "update", "delete"]
        modules.append(ModuleRequirement(label=label, token=token, crud_operations=line_crud, source="explicit"))
        if line_crud:
            crud_map[token] = list(line_crud)

    return modules[:16], crud_map


def extract_structured_requirements(
    goal: str,
    stack: Optional[dict[str, Any]] = None,
) -> ProjectRequirements:
    """Extracts schema-validated structured requirements from bulleted, numbered, prose, or mixed prompts.

    Never silently treats an empty or ambiguous prompt as a valid zero-requirement project.
    """
    raw_goal = (goal or "").strip()
    if not raw_goal:
        return ProjectRequirements(
            is_ambiguous=True,
            valid=False,
            validation_issues=["Prompt is empty; no project requirements could be extracted."],
            extraction_source="deterministic",
        )

    eff_stack = stack or detect_project_stack(raw_goal)
    norm = _normalize_prompt_typos(raw_goal)
    has_backend = bool(eff_stack.get("has_backend"))

    modules, crud_map = _extract_list_modules_with_crud(norm)
    seen_tokens = {m.token for m in modules}

    pages = _extract_pages_from_text(norm)
    features = _extract_domain_features(norm)
    auth_caps = _extract_auth_capabilities(norm, has_backend=has_backend)
    ui_reqs = _extract_ui_requirements(norm, eff_stack)
    be_reqs = _extract_backend_requirements(norm, eff_stack)
    db_reqs = _extract_database_requirements(norm, eff_stack)

    # Supplement pages from explicit modules (e.g. dashboard/auth) without overwriting prose pages
    if "dashboard" in seen_tokens and "dashboard" not in pages:
        pages.append("dashboard")
    if "auth.login" in auth_caps and "login" not in pages:
        pages.append("login")
    if "auth.register" in auth_caps and "register" not in pages:
        pages.append("register")

    # Supplement modules from prose pages/features when prompt had no structured list
    # (or mixed prose additions not captured by list regexes)
    prose_module_candidates: list[tuple[str, str, list[str]]] = []
    if "live bidding" in features:
        prose_module_candidates.append(("Live Bidding", "bidding", ["create", "read"]))
    if "vehicle inspection" in features:
        prose_module_candidates.append(("Vehicle Inspection", "inspection", ["read"]))
    if "car listings" in features:
        prose_module_candidates.append(("Car Listings", "car", ["read"]))
    # Extract concrete single-domain nouns from concise prompts like "FastAPI API for inventory" or "... SQLite shop"
    if not modules:
        _domain_kw_map: dict[str, tuple[str, list[str]]] = {
            "inventory": ("Inventory", ["create", "read", "update", "delete"]),
            "shop": ("Shop", ["create", "read", "update", "delete"]),
            "store": ("Store", ["create", "read", "update", "delete"]),
            "ecommerce": ("Ecommerce", ["create", "read", "update", "delete"]),
            "commerce": ("Ecommerce", ["create", "read", "update", "delete"]),
            "blog": ("Blog", ["create", "read", "update", "delete"]),
            "todo": ("Todo", ["create", "read", "update", "delete"]),
            "task": ("Task", ["create", "read", "update", "delete"]),
            "expense": ("Expense", ["create", "read", "update", "delete"]),
            "note": ("Note", ["create", "read", "update", "delete"]),
            "booking": ("Booking", ["create", "read", "update", "delete"]),
            "chat": ("Chat", ["create", "read"]),
            "library": ("Library", ["create", "read", "update", "delete"]),
            "hospital": ("Hospital", ["create", "read", "update", "delete"]),
            "clinic": ("Clinic", ["create", "read", "update", "delete"]),
            "hotel": ("Hotel", ["create", "read", "update", "delete"]),
            "restaurant": ("Restaurant", ["create", "read", "update", "delete"]),
            "school": ("School", ["create", "read", "update", "delete"]),
            "student": ("Student", ["create", "read", "update", "delete"]),
            "employee": ("Employee", ["create", "read", "update", "delete"]),
            "product": ("Product", ["create", "read", "update", "delete"]),
            "order": ("Order", ["create", "read", "update", "delete"]),
            "invoice": ("Invoice", ["create", "read", "update", "delete"]),
        }
        norm_for_dom = re.sub(r"\be[\s-]+commerce\b", "ecommerce", norm.lower())
        norm_words = [_singularize_module_word(w) for w in re.findall(r"[A-Za-z]+", norm_for_dom)]
        for w in norm_words:
            if w in _domain_kw_map and w not in seen_tokens:
                lbl, ops = _domain_kw_map[w]
                prose_module_candidates.append((lbl, w, ops))
                break
        if not prose_module_candidates:
            m_for = re.search(
                r"\b(?:for|about|managing|tracking)\s+(?:an?\s+|the\s+)?([A-Za-z][A-Za-z0-9]{2,24})\b",
                norm,
                re.IGNORECASE,
            )
            if m_for:
                cand_tok = _singularize_module_word(m_for.group(1).lower())
                if cand_tok not in _MODULE_STOPWORDS and len(cand_tok) >= 3:
                    prose_module_candidates.append((cand_tok.capitalize(), cand_tok, ["create", "read", "update", "delete"]))
    for p_name in pages:
        if p_name in ("home", "about", "contact", "login", "register", "profile", "settings"):
            continue
        if p_name == "dashboard" and "dashboard" not in seen_tokens:
            prose_module_candidates.append(("Dashboard", "dashboard", ["read"]))
        elif p_name == "services" and "service" not in seen_tokens and not modules:
            prose_module_candidates.append(("Services", "service", ["read"]))

    for lbl, tok, ops in prose_module_candidates:
        if tok not in seen_tokens:
            seen_tokens.add(tok)
            modules.append(ModuleRequirement(label=lbl, token=tok, crud_operations=ops, source="prose"))
            if ops and tok not in crud_map:
                crud_map[tok] = list(ops)

    # Apply auth module only when auth capabilities were extracted and list parsing didn't add it
    if auth_caps and "auth" not in seen_tokens:
        seen_tokens.add("auth")
        modules.append(ModuleRequirement(label="Authentication", token="auth", crud_operations=[], source="prose"))

    # Global CRUD signal (e.g. "with full CRUD operations") enriches domain modules missing explicit ops
    global_crud = _extract_crud_ops_from_phrase(norm) if re.search(r"\bcrud\b", norm, re.IGNORECASE) else []
    if global_crud:
        updated_mods: list[ModuleRequirement] = []
        for m in modules:
            if m.token not in ("dashboard", "auth") and not m.crud_operations:
                m = m.model_copy(update={"crud_operations": list(global_crud)})
                crud_map[m.token] = list(global_crud)
            updated_mods.append(m)
        modules = updated_mods

    # Validate non-emptiness — never silently treat zero requirements as valid
    issues: list[str] = []
    is_ambiguous = False
    has_meaningful = bool(modules or pages or features)
    if not has_meaningful:
        is_ambiguous = True
        issues.append(
            "Prompt is too ambiguous or incomplete: no domain modules, pages, or features could be extracted."
        )
    elif len(raw_goal.split()) < 3 and not modules and not pages:
        is_ambiguous = True
        issues.append("Prompt is too brief to derive concrete project requirements.")

    return ProjectRequirements(
        modules=modules[:16],
        pages=pages,
        features=features,
        crud_operations=crud_map,
        auth_capabilities=auth_caps,
        ui_requirements=ui_reqs,
        backend_requirements=be_reqs,
        database_requirements=db_reqs,
        is_ambiguous=is_ambiguous,
        valid=not issues,
        validation_issues=issues,
        extraction_source="deterministic",
    )


def validate_requirements_structure(raw_data: Any) -> ProjectRequirements:
    """Validates raw JSON/dict requirements against the ProjectRequirements Pydantic schema."""
    if not isinstance(raw_data, dict):
        return ProjectRequirements(
            is_ambiguous=True,
            valid=False,
            validation_issues=["Structured requirements payload must be a JSON object."],
            extraction_source="llm_structured",
        )
    try:
        # Accept simple string entries in modules[] from LLM outputs
        payload = dict(raw_data)
        norm_mods: list[Any] = []
        for item in payload.get("modules") or []:
            if isinstance(item, str) and item.strip():
                lbl = item.strip()
                lbl_words = re.findall(r"[A-Za-z0-9]+", lbl.lower())
                tok = _pick_module_token(lbl_words) if lbl_words else ""
                if tok:
                    norm_mods.append({"label": lbl, "token": tok, "source": "llm"})
            elif isinstance(item, dict):
                norm_mods.append(item)
        payload["modules"] = norm_mods
        payload["extraction_source"] = "llm_structured"
        req = ProjectRequirements.model_validate(payload)
        issues = list(req.validation_issues)
        has_meaningful = bool(req.modules or req.pages or req.features)
        if not has_meaningful:
            issues.append("Extracted requirements JSON contains no modules, pages, or features.")
        return req.model_copy(update={
            "is_ambiguous": not has_meaningful,
            "valid": has_meaningful and not issues,
            "validation_issues": issues,
        })
    except Exception as exc:
        return ProjectRequirements(
            is_ambiguous=True,
            valid=False,
            validation_issues=[f"Requirements schema validation failed: {exc}"],
            extraction_source="llm_structured",
        )


def merge_requirements(base: ProjectRequirements, incoming: ProjectRequirements) -> ProjectRequirements:
    """Merges deterministic and LLM-extracted ProjectRequirements without losing validated items."""
    mods_by_tok: dict[str, ModuleRequirement] = {m.token: m for m in base.modules}
    for m in incoming.modules:
        if m.token not in mods_by_tok:
            mods_by_tok[m.token] = m
        elif not mods_by_tok[m.token].crud_operations and m.crud_operations:
            mods_by_tok[m.token] = mods_by_tok[m.token].model_copy(update={"crud_operations": list(m.crud_operations)})
    merged_crud: dict[str, list[str]] = {k: list(v) for k, v in base.crud_operations.items()}
    for k, v in incoming.crud_operations.items():
        merged_crud[k] = list(dict.fromkeys(list(merged_crud.get(k) or []) + list(v)))
    merged_mods = list(mods_by_tok.values())
    merged_pages = list(dict.fromkeys(list(base.pages) + list(incoming.pages)))
    merged_features = list(dict.fromkeys(list(base.features) + list(incoming.features)))
    has_meaningful = bool(merged_mods or merged_pages or merged_features)
    return ProjectRequirements(
        modules=merged_mods[:16],
        pages=merged_pages,
        features=merged_features,
        crud_operations=merged_crud,
        auth_capabilities=list(dict.fromkeys(list(base.auth_capabilities) + list(incoming.auth_capabilities))),
        ui_requirements=list(dict.fromkeys(list(base.ui_requirements) + list(incoming.ui_requirements))),
        backend_requirements=list(dict.fromkeys(list(base.backend_requirements) + list(incoming.backend_requirements))),
        database_requirements=list(dict.fromkeys(list(base.database_requirements) + list(incoming.database_requirements))),
        is_ambiguous=not has_meaningful,
        valid=has_meaningful,
        validation_issues=[] if has_meaningful else ["No domain modules, pages, or features extracted after correction attempt."],
        extraction_source="hybrid",
    )


def build_requirements_extraction_prompt(goal: str, stack: dict[str, Any]) -> str:
    """Builds a bounded LLM prompt to extract structured requirements when deterministic parsing is ambiguous."""
    example = {
        "modules": [{"label": "Patient Management", "token": "patient", "crud_operations": ["create", "read", "update", "delete"]}],
        "pages": ["home", "dashboard", "services", "about", "contact"],
        "features": ["live bidding", "vehicle inspection"],
        "crud_operations": {"patient": ["create", "read", "update", "delete"]},
        "auth_capabilities": ["auth.login", "auth.register", "auth.password_hashing", "auth.protected_routes"],
        "ui_requirements": ["navbar", "responsive design"],
        "backend_requirements": ["rest api", "input validation"],
        "database_requirements": ["sqlite", "persistence"],
    }
    return (
        f"Extract structured requirements from this project request:\n{goal}\n\n"
        f"{_stack_summary(stack)}\n\n"
        "Allowed auth_capabilities ONLY: auth.login, auth.register, auth.password_hashing, auth.protected_routes.\n"
        "Allowed crud_operations ONLY: create, read, update, delete.\n"
        "Return ONLY a JSON object wrapped as:\n"
        "=== REQUIREMENTS_JSON ===\n"
        "```json\n"
        + json.dumps(example, indent=2)
        + "\n```"
    )


def parse_requirements_output(text: str) -> ProjectRequirements:
    """Parses and schema-validates a === REQUIREMENTS_JSON === block from LLM output."""
    raw = (text or "").strip()
    if not raw:
        return ProjectRequirements(
            is_ambiguous=True,
            valid=False,
            validation_issues=["Empty requirements extraction response."],
            extraction_source="llm_structured",
        )
    json_str = ""
    m = re.search(r"===\s*REQUIREMENTS_JSON\s*===\s*```(?:json)?\s*([\s\S]*?)\s*```", raw, re.IGNORECASE)
    if m:
        json_str = m.group(1).strip()
    else:
        m2 = re.search(r"```json\s*([\s\S]*?)\s*```", raw, re.IGNORECASE)
        if m2:
            json_str = m2.group(1).strip()
        elif "{" in raw:
            try:
                decoder = json.JSONDecoder()
                parsed_obj, _ = decoder.raw_decode(raw[raw.index("{"):])
                return validate_requirements_structure(parsed_obj)
            except json.JSONDecodeError:
                json_str = ""
    if not json_str:
        return ProjectRequirements(
            is_ambiguous=True,
            valid=False,
            validation_issues=["No valid === REQUIREMENTS_JSON === block returned."],
            extraction_source="llm_structured",
        )
    try:
        parsed = json.loads(json_str)
    except json.JSONDecodeError as exc:
        return ProjectRequirements(
            is_ambiguous=True,
            valid=False,
            validation_issues=[f"Malformed REQUIREMENTS_JSON: {exc.msg}"],
            extraction_source="llm_structured",
        )
    return validate_requirements_structure(parsed)


def extract_requested_modules(goal: str) -> list[dict[str, str]]:
    """Extracts explicit domain modules requested in bullets, numbered lists, 'Include/Implement ...' clauses,
    or natural-language prose prompts.

    Returns a deduplicated list of ``{"label": ..., "token": ...}`` dicts.
    """
    raw_goal = (goal or "").strip()
    if not raw_goal:
        return []
    list_mods, _ = _extract_list_modules_with_crud(raw_goal)
    if list_mods:
        return [{"label": m.label, "token": m.token} for m in list_mods]
    structured = extract_structured_requirements(raw_goal)
    return [{"label": m.label, "token": m.token} for m in structured.modules]


def sanitize_relative_project_path(raw_path: str) -> str:
    """Validates and normalizes a relative path inside a generated project bundle."""
    p = (raw_path or "").strip().strip("`").strip('"').strip("'").replace("\\", "/")
    p = re.sub(r"^/+", "", p)
    p = re.sub(r"^\./", "", p)
    if not p or "\x00" in p or ":" in p.split("/")[0]:
        raise ValidationError(f"Invalid generated file path: {raw_path!r}")

    parts = [seg for seg in p.split("/") if seg and seg != "."]
    if not parts or any(seg == ".." for seg in parts):
        raise ValidationError(f"Unsafe path traversal detected in generated file path: {raw_path!r}")

    clean_parts = []
    for seg in parts:
        cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", seg)
        if not cleaned or cleaned in (".", ".."):
            raise ValidationError(f"Invalid segment in generated file path: {raw_path!r}")
        clean_parts.append(cleaned)

    rel = "/".join(clean_parts)
    filename = clean_parts[-1]
    suffix = Path(filename).suffix.lower()

    if suffix in PROJECT_FORBIDDEN_EXTENSIONS:
        raise ValidationError(f"Disallowed file extension in generated project: {suffix}")
    if filename in PROJECT_SPECIAL_FILENAMES:
        return rel
    if suffix not in PROJECT_WRITABLE_EXTENSIONS:
        raise ValidationError(f"Unsupported generated project file extension: {suffix or filename}")
    return rel


_TRUNCATED_FINISH_REASONS = frozenset({"length", "max_tokens", "max_output_tokens"})
_END_FILE_RE = re.compile(r"(?:^|\n)===\s*END\s+FILE\s*===\s*(?:\n|$)")
_FENCE_OPEN_RE = re.compile(r"^```[a-zA-Z0-9_.-]*[ \t]*\r?\n")


@dataclass
class ParsedMultiFileResult:
    """Structured parse outcome preserving truncation, rejection, duplicate, and fence-stripping diagnostics."""

    files: dict[str, str] = field(default_factory=dict)
    truncated_files: list[str] = field(default_factory=list)
    stripped_fences: list[str] = field(default_factory=list)
    rejected_files: list[dict[str, str]] = field(default_factory=list)
    duplicate_files: list[str] = field(default_factory=list)
    unclosed_tail: bool = False

    @property
    def complete_files(self) -> dict[str, str]:
        """Returns only files that were cleanly closed (excludes truncated sections)."""
        bad = set(self.truncated_files)
        return {p: c for p, c in self.files.items() if p not in bad}


def is_response_truncated(
    text: str,
    raw_metadata: Optional[dict[str, Any]] = None,
    *,
    expect_files: bool = False,
) -> tuple[bool, Optional[str]]:
    """Checks provider finish_reason/raw_metadata and (for file outputs) unclosed fences."""
    meta = raw_metadata if isinstance(raw_metadata, dict) else {}
    finish = str(meta.get("finish_reason") or "").strip().lower()
    if meta.get("truncated") is True or finish in _TRUNCATED_FINISH_REASONS:
        return True, f"provider_truncated (finish_reason={finish or 'max_tokens'})"
    if expect_files and text:
        parsed = parse_multi_file_output_detailed(text)
        if parsed.truncated_files:
            return True, f"unclosed_file_section ({', '.join(parsed.truncated_files[:4])})"
    return False, None


_STANDALONE_CLOSE_FENCE_RE = re.compile(r"(?:^|\n)[ \t]*```[ \t]*(?=\r?\n|$)")
_CODE_TAIL_RE = re.compile(
    r"(?:^\s*(?:return|export|import|def|class|const|let|var|function|public|private|protected|"
    r"if|elif|else|for|while|with|try|except|catch|finally|async|await|throw|package|func|type|struct)\b"
    r"|[;{}()=,]\s*$"
    r"|</[A-Za-z][A-Za-z0-9]*>)",
    re.MULTILINE,
)
_UNFENCED_SOURCE_EXTS = (
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".java", ".go", ".rs", ".cs", ".php", ".c", ".cpp", ".h", ".hpp",
    ".kt", ".kts", ".scala", ".swift", ".dart", ".vue", ".svelte",
)
_UNFENCED_TAIL_INCOMPLETE_RE = re.compile(
    r"(?:[=,:(\[{+\-*/\\]\s*$|\b(?:def|class|from|import|export|const|let|var|function|return|if|elif|else|for|while|with|try|except|public|private|protected)\s*$)"
)


def _looks_like_code_tail(text: str) -> bool:
    """Returns True when text after a closing fence looks like continued source code rather than prose."""
    return bool(_CODE_TAIL_RE.search(text or ""))


def _looks_like_truncated_unfenced_code(content: str, raw_path: str) -> bool:
    """Conservative syntax/delimiter check for unfenced blocks lacking === END FILE ===."""
    low = (raw_path or "").lower()
    if not low.endswith(_UNFENCED_SOURCE_EXTS):
        return False
    stripped = (content or "").rstrip()
    if not stripped:
        return True
    if _UNFENCED_TAIL_INCOMPLETE_RE.search(stripped):
        return True
    if low.endswith(".py"):
        try:
            ast.parse(stripped, filename=raw_path)
            return False
        except SyntaxError as exc:
            msg = str(exc.msg or "").lower()
            if any(
                tok in msg
                for tok in (
                    "never closed",
                    "unterminated",
                    "unexpected eof",
                    "eof while scanning",
                    "expected an indented block",
                    "expected ':'",
                )
            ):
                return True
            if exc.lineno is not None and exc.lineno >= max(len(stripped.splitlines()) - 1, 1):
                return True
            return False
    # Lightweight delimiter balance check for brace-delimited source languages (ignore comments/strings)
    in_str: Optional[str] = None
    in_line_comment = False
    in_block_comment = False
    escape = False
    braces = 0
    parens = 0
    brackets = 0
    i = 0
    n = len(stripped)
    while i < n:
        ch = stripped[i]
        nxt = stripped[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_str is not None:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == in_str:
                in_str = None
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
            i += 1
            continue
        if ch == "{":
            braces += 1
        elif ch == "}":
            braces -= 1
        elif ch == "(":
            parens += 1
        elif ch == ")":
            parens -= 1
        elif ch == "[":
            brackets += 1
        elif ch == "]":
            brackets -= 1
        i += 1
    return in_str is not None or braces > 0 or parens > 0 or brackets > 0


def _strip_section_fences(section: str, raw_path: str) -> tuple[str, bool, bool]:
    """Strips wrapper Markdown code fences cleanly even if the closing fence was truncated.

    Returns ``(clean_body, had_stripped_fence, is_truncated)``.
    """
    explicit_end = False
    end_m = _END_FILE_RE.search(section)
    if end_m:
        section = section[: end_m.start()].strip()
        explicit_end = True

    is_markdown = raw_path.lower().endswith((".md", ".markdown"))
    fence_open = _FENCE_OPEN_RE.match(section)
    if not fence_open:
        if explicit_end:
            return section, False, False
        return section, False, _looks_like_truncated_unfenced_code(section, raw_path)

    inner = section[fence_open.end():]
    close_matches = list(_STANDALONE_CLOSE_FENCE_RE.finditer(inner))
    if close_matches:
        last_m = close_matches[-1]
        body_before = inner[: last_m.start()]
        after = inner[last_m.end() :].strip()
        if after == "":
            return body_before, True, False
        if not is_markdown:
            # Protect inner triple-backtick literals (e.g. template strings) when unclosed code follows.
            if not explicit_end and _looks_like_code_tail(after):
                return inner, True, True
            if explicit_end and _looks_like_code_tail(after):
                return inner, True, True
            return body_before, True, False
        # Markdown file containing nested fences: ensure outer close exists
        if inner.rstrip().endswith("```"):
            return inner[: inner.rstrip().rfind("```")].rstrip(), True, False
        return inner, True, (not explicit_end)
    if inner.rstrip().endswith("```"):
        stripped = inner.rstrip()[:-3]
        return stripped, True, False
    # Opening fence had NO closing fence -> always strip opening fence AND flag truncated!
    return inner, True, (not explicit_end)


def parse_multi_file_output_detailed(
    text: str,
    *,
    strip_root_prefix: Optional[str] = None,
) -> ParsedMultiFileResult:
    """Parses multi-file LLM output with truncation detection and safe fence stripping.

    Always strips stray opening Markdown fences even when a closing fence was cut off,
    and records incomplete sections in ``truncated_files`` so callers can preserve valid
    files without saving truncated code as complete.
    """
    result = ParsedMultiFileResult()
    if not text:
        return result

    header_re = re.compile(r"(?:^|\n)===\s*FILE:\s*([^\n=]+?)\s*===\s*\r?\n")
    matches = list(header_re.finditer(text))
    for i, m in enumerate(matches):
        raw_path = m.group(1).strip()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        section = text[start:end].strip()
        clean_body, stripped_fence, is_trunc = _strip_section_fences(section, raw_path)
        if not raw_path or not clean_body.strip():
            result.rejected_files.append({"path": raw_path or "<empty>", "reason": "empty_file_content"})
            logger.warning(f"Project parser skipped empty file block: {raw_path!r}")
            continue
        try:
            rel = sanitize_relative_project_path(raw_path)
        except ValidationError as exc:
            result.rejected_files.append({"path": raw_path, "reason": exc.message})
            logger.warning(f"Project parser rejected file path {raw_path!r}: {exc.message}")
            continue
        if strip_root_prefix and rel.startswith(strip_root_prefix + "/"):
            rel = rel[len(strip_root_prefix) + 1 :]
        already_exists = rel in result.files
        existing_was_complete = already_exists and rel not in result.truncated_files
        if already_exists:
            if rel not in result.duplicate_files:
                result.duplicate_files.append(rel)
            if existing_was_complete and is_trunc:
                logger.warning(
                    f"Project parser saw truncated duplicate file block for {rel!r}; preserving earlier complete section."
                )
                continue
            logger.warning(f"Project parser saw duplicate file block for {rel!r}; keeping latest section.")
        if not raw_path.lower().endswith((".md", ".markdown")):
            lines = clean_body.rstrip().splitlines()
            while lines and lines[-1].strip() == "```":
                lines.pop()
                stripped_fence = True
            clean_body = "\n".join(lines)
        result.files[rel] = clean_body.rstrip() + "\n"
        if stripped_fence and rel not in result.stripped_fences:
            result.stripped_fences.append(rel)
        if not is_trunc and rel in result.truncated_files:
            result.truncated_files.remove(rel)
        if is_trunc and rel not in result.truncated_files:
            result.truncated_files.append(rel)
            logger.warning(f"Project parser detected truncated/unclosed file section: {rel!r}")
            if i == len(matches) - 1:
                result.unclosed_tail = True

    if matches:
        return result

    # Fallback regexes only when no === FILE: ... === headers were emitted
    for m in _FILE_BLOCK_RE.finditer(text):
        raw_path = (m.group(1) or m.group(2) or m.group(3) or m.group(4) or m.group(5) or "").strip()
        body = m.group(6) or ""
        if not raw_path or not body.strip():
            continue
        try:
            rel = sanitize_relative_project_path(raw_path)
        except ValidationError as exc:
            result.rejected_files.append({"path": raw_path, "reason": exc.message})
            logger.warning(f"Project parser (fallback) rejected file path {raw_path!r}: {exc.message}")
            continue
        if strip_root_prefix and rel.startswith(strip_root_prefix + "/"):
            rel = rel[len(strip_root_prefix) + 1 :]
        if rel in result.files:
            if rel not in result.duplicate_files:
                result.duplicate_files.append(rel)
        else:
            result.files[rel] = body.rstrip() + "\n"

    for m in _ALT_FILE_BLOCK_RE.finditer(text):
        raw_path = (m.group(1) or "").strip()
        body = m.group(2) or ""
        if not raw_path or not body.strip():
            continue
        try:
            rel = sanitize_relative_project_path(raw_path)
        except ValidationError as exc:
            result.rejected_files.append({"path": raw_path, "reason": exc.message})
            logger.warning(f"Project parser (alt fence) rejected file path {raw_path!r}: {exc.message}")
            continue
        if strip_root_prefix and rel.startswith(strip_root_prefix + "/"):
            rel = rel[len(strip_root_prefix) + 1 :]
        if rel in result.files:
            if rel not in result.duplicate_files:
                result.duplicate_files.append(rel)
        else:
            result.files[rel] = body.rstrip() + "\n"

    # Detect unclosed trailing fallback file block so truncated responses trigger recovery instead of silent drop
    fallback_opens = list(_UNCLOSED_FALLBACK_RE.finditer(text))
    if fallback_opens:
        um = fallback_opens[-1]
        raw_tail = (um.group(1) or um.group(2) or um.group(3) or um.group(4) or "").strip()
        tail_body = text[um.end():].strip()
        if raw_tail and tail_body and "```" not in tail_body:
            try:
                rel_tail = sanitize_relative_project_path(raw_tail)
                if strip_root_prefix and rel_tail.startswith(strip_root_prefix + "/"):
                    rel_tail = rel_tail[len(strip_root_prefix) + 1 :]
                if rel_tail not in result.files:
                    result.files[rel_tail] = tail_body.rstrip() + "\n"
                    result.truncated_files.append(rel_tail)
                    result.unclosed_tail = True
                    logger.warning(f"Project parser (fallback) recovered unclosed truncated file: {rel_tail!r}")
            except ValidationError as exc:
                result.rejected_files.append({"path": raw_tail, "reason": exc.message})

    if result.files:
        logger.info(
            f"Project parser recovered {len(result.files)} file(s) using fallback format "
            f"(truncated={len(result.truncated_files)}, rejected={len(result.rejected_files)})."
        )
    return result


def parse_multi_file_output(text: str, *, strip_root_prefix: Optional[str] = None) -> dict[str, str]:
    """Backward-compatible wrapper returning parsed files with stray opening fences stripped."""
    return parse_multi_file_output_detailed(text, strip_root_prefix=strip_root_prefix).files


def _stack_summary(stack: dict[str, Any]) -> str:
    parts = [f"Project slug: {stack['slug']}"]
    if stack["languages"]:
        parts.append(f"Languages: {', '.join(stack['languages'])}")
    if stack["frontend"]:
        parts.append(f"Frontend: {stack['frontend']}")
    if stack["backend"]:
        parts.append(f"Backend: {stack['backend']}")
    if stack.get("build_tool"):
        excl = " (ONLY — do not use the other build tool)" if stack.get("build_tool_exclusive") else ""
        parts.append(f"Build tool: {stack['build_tool']}{excl}")
    if stack["databases"]:
        parts.append(f"Database(s): {', '.join(stack['databases'])}")
    if stack["ai_ml"]:
        parts.append(f"AI/ML components: {', '.join(stack['ai_ml'])}")
    return "\n".join(parts)


def infer_layer_for_path(rel_path: str) -> str:
    """Infers a canonical generation batch layer from a normalized relative file path."""
    norm = (rel_path or "").replace("\\", "/").lstrip("/").lower()
    name = Path(norm).name
    if name in ("readme.md",) or norm.startswith("docs/"):
        return "docs"
    if (
        norm.startswith(("tests/", "test/"))
        or "/tests/" in f"/{norm}"
        or "/__tests__/" in f"/{norm}"
        or name.startswith("test_")
        or name.endswith(("_test.py", "_test.go", ".test.js", ".test.jsx", ".test.ts", ".test.tsx", ".spec.js", ".spec.ts", ".spec.tsx", "tests.java"))
    ):
        return "tests"
    if name in (
        "docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml",
        "dockerfile", ".dockerignore", ".gitignore", ".editorconfig",
    ) or (name == ".env.example" and "/" not in norm):
        return "config"
    if (
        norm.startswith("frontend/")
        or norm.endswith((".jsx", ".tsx", ".vue", ".svelte"))
        or name in (
            "angular.json", "next.config.js", "next.config.mjs", "next.config.ts",
            "svelte.config.js", "vite.config.js", "vite.config.ts",
            "package.json", "index.html", "tsconfig.json", "tailwind.config.js", "postcss.config.js",
        )
        or (
            name in ("api.js", "api.ts", "client.js", "client.ts", "main.js", "main.ts", "app.js", "app.ts")
            and norm.startswith("src/")
        )
        or (norm.startswith("src/services/") and norm.endswith((".js", ".ts", ".jsx", ".tsx")))
        or norm.startswith(("src/components/", "src/pages/", "src/contexts/", "src/context/"))
    ):
        if (
            name in (
                "package.json",
                "vite.config.js",
                "vite.config.ts",
                "next.config.js",
                "next.config.mjs",
                "next.config.ts",
                "svelte.config.js",
                "angular.json",
                "index.html",
                "tsconfig.json",
                "tailwind.config.js",
                "postcss.config.js",
                "main.jsx",
                "main.tsx",
                "main.js",
                "main.ts",
                "layout.tsx",
                "layout.jsx",
                "layout.js",
                "_app.tsx",
                "_app.jsx",
                "app.html",
                "api.js",
                "api.ts",
                "client.js",
                "client.ts",
            )
            or "/api/" in f"/{norm}"
            or "/services/" in f"/{norm}"
            or "/context/" in f"/{norm}"
            or "/contexts/" in f"/{norm}"
        ):
            return "frontend_core"
        return "frontend_ui"
    if (
        norm.startswith(("backend/", "src/main/java/", "src/main/resources/", "src/test/java/"))
        or norm.endswith((".py", ".java", ".go", ".rs", ".php", ".cs"))
        or name in (
            "cargo.toml", "pom.xml", "build.gradle", "build.gradle.kts",
            "settings.gradle", "settings.gradle.kts", "application.properties",
            "application.yml", "application.yaml", "requirements.txt", "go.mod", "composer.json",
        )
        or norm.endswith(".csproj")
    ):
        if "/services/" in f"/{norm}" or "/service/" in f"/{norm}" or name.endswith(".service.ts"):
            return "backend_services"
        if (
            "/routes/" in f"/{norm}"
            or "/routers/" in f"/{norm}"
            or "/controller/" in f"/{norm}"
            or "/controllers/" in f"/{norm}"
            or name.endswith((".controller.ts", ".module.ts", "application.java"))
            or name in ("main.py", "app.py", "server.js", "server.ts", "main.ts", "main.rs", "program.cs")
        ):
            return "backend_entry"
        return "backend_core"
    return "config"


_LAYER_ALIASES: dict[str, str] = {
    "backend_core": "backend_core",
    "core": "backend_core",
    "models": "backend_core",
    "schemas": "backend_core",
    "backend_services": "backend_services",
    "services": "backend_services",
    "service": "backend_services",
    "backend_entry": "backend_entry",
    "backend_routes": "backend_entry",
    "routes": "backend_entry",
    "routers": "backend_entry",
    "controllers": "backend_entry",
    "entry": "backend_entry",
    "frontend_core": "frontend_core",
    "frontend_ui": "frontend_ui",
    "frontend_components": "frontend_ui",
    "frontend_pages": "frontend_ui",
    "components": "frontend_ui",
    "pages": "frontend_ui",
    "config": "config",
    "docker": "config",
    "infra": "config",
    "root": "config",
    "docs": "docs",
    "tests": "tests",
}


def parse_project_blueprint(plan_text: str) -> dict[str, Any]:
    """Extracts a structured, path-sanitized project blueprint from plan_project output.

    Gracefully returns empty collections for legacy prose-only architecture plans.
    """
    empty: dict[str, Any] = {
        "folders": [],
        "required_files": [],
        "dependencies": {"python": [], "node": []},
        "entry_points": {},
        "api_endpoints": [],
        "contracts": [],
        "raw_plan": (plan_text or "").strip(),
    }
    if not plan_text:
        return empty

    candidate_json: Optional[str] = None
    marker_m = re.search(
        r"===\s*BLUEPRINT_JSON\s*===\s*(?:```json\s*)?(\{[\s\S]*?\})\s*(?:```|===\s*END\s+BLUEPRINT\s*===|$)",
        plan_text,
        re.IGNORECASE,
    )
    if marker_m:
        candidate_json = marker_m.group(1)
    else:
        for bm in reversed(list(re.finditer(r"```json\s*(\{[\s\S]*?\})\s*```", plan_text, re.IGNORECASE))):
            if '"required_files"' in bm.group(1):
                candidate_json = bm.group(1)
                break

    if not candidate_json:
        # Recover JSON even if wrapped without closing fence or slightly after blueprint heading
        brace_idx = text_after_marker = None
        mk = re.search(r"===\s*BLUEPRINT_JSON\s*===", plan_text, re.IGNORECASE)
        if mk:
            text_after_marker = plan_text[mk.end():]
            brace_idx = text_after_marker.find("{")
        if text_after_marker is not None and brace_idx is not None and brace_idx >= 0:
            depth = 0
            in_str = False
            esc = False
            for idx, ch in enumerate(text_after_marker[brace_idx:], start=brace_idx):
                if esc:
                    esc = False
                    continue
                if ch == "\\" and in_str:
                    esc = True
                    continue
                if ch == '"':
                    in_str = not in_str
                    continue
                if in_str:
                    continue
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        candidate_json = text_after_marker[brace_idx : idx + 1]
                        break
    if not candidate_json:
        logger.warning("Project blueprint parser found no BLUEPRINT_JSON block in planner output.")
        return empty
    # Strip trailing commas before } or ] that LLMs occasionally emit
    cleaned_json = re.sub(r",\s*([}\]])", r"\1", candidate_json)
    try:
        raw = json.loads(cleaned_json)
    except Exception as exc:
        logger.warning(f"Project blueprint parser failed to decode BLUEPRINT_JSON: {exc}")
        return empty
    if not isinstance(raw, dict):
        return empty

    req_files: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    for item in raw.get("required_files") or []:
        if isinstance(item, str):
            raw_path, raw_layer, purpose = item, "", ""
        elif isinstance(item, dict):
            raw_path = str(item.get("path") or "")
            raw_layer = str(item.get("layer") or "").strip().lower()
            purpose = str(item.get("purpose") or "")[:180]
        else:
            continue
        if not raw_path.strip():
            continue
        try:
            clean_path = sanitize_relative_project_path(raw_path.strip())
        except ValidationError:
            continue
        if clean_path in seen_paths:
            continue
        seen_paths.add(clean_path)
        layer = _LAYER_ALIASES.get(raw_layer) or infer_layer_for_path(clean_path)
        req_files.append({"path": clean_path, "layer": layer, "purpose": purpose})

    folders: list[str] = []
    for f in raw.get("folders") or []:
        if isinstance(f, str) and f.strip() and ".." not in f and not f.strip().startswith("/"):
            folders.append(f.strip().replace("\\", "/").strip("/"))

    deps_raw = raw.get("dependencies") if isinstance(raw.get("dependencies"), dict) else {}
    deps: dict[str, list[str]] = {
        "python": [str(d).strip() for d in (deps_raw.get("python") or []) if str(d).strip()],
        "node": [str(d).strip() for d in (deps_raw.get("node") or []) if str(d).strip()],
    }
    if deps_raw.get("java"):
        deps["java"] = [str(d).strip() for d in deps_raw["java"] if str(d).strip()]

    entries: dict[str, str] = {}
    if isinstance(raw.get("entry_points"), dict):
        for k, v in raw["entry_points"].items():
            if isinstance(v, str) and v.strip():
                try:
                    entries[str(k)] = sanitize_relative_project_path(v.strip())
                except ValidationError:
                    continue

    endpoints: list[dict[str, str]] = []
    for ep in raw.get("api_endpoints") or []:
        if isinstance(ep, dict) and ep.get("path"):
            endpoints.append({
                "method": str(ep.get("method") or "GET").upper(),
                "path": str(ep["path"]),
            })
        elif isinstance(ep, str) and ep.strip():
            endpoints.append({"method": "ANY", "path": ep.strip()})

    contracts = [str(c)[:240] for c in (raw.get("contracts") or []) if str(c).strip()]

    return {
        "folders": folders,
        "required_files": req_files,
        "dependencies": deps,
        "entry_points": entries,
        "api_endpoints": endpoints,
        "contracts": contracts,
        "raw_plan": plan_text.strip(),
    }


MAX_FILES_PER_BATCH = 6


def _chunk_batch_targets(batches: list[dict[str, Any]], max_files: int = MAX_FILES_PER_BATCH) -> list[dict[str, Any]]:
    """Splits oversized layer batches (> max_files) into manageable sub-batches to prevent truncation."""
    effective_max = max(1, min(int(max_files or MAX_FILES_PER_BATCH), MAX_FILES_PER_BATCH))
    out: list[dict[str, Any]] = []
    for b in batches:
        targets = list(b.get("target_files") or [])
        if len(targets) <= effective_max:
            out.append(b)
            continue
        for idx in range(0, len(targets), effective_max):
            part_num = (idx // effective_max) + 1
            total_parts = (len(targets) + effective_max - 1) // effective_max
            out.append({
                "key": f"{b['key']}_part{part_num}",
                "label": f"{b['label']} (part {part_num}/{total_parts})",
                "target_files": targets[idx : idx + effective_max],
                "layers": list(b.get("layers") or []),
            })
    return out


def _dependency_sort_targets(layer_key: str, targets: list[str]) -> list[str]:
    """Orders files inside a layer batch so leaf modules precede entry/aggregator files.

    Prevents oversized batches split at MAX_FILES_PER_BATCH from generating main.py/App.jsx
    before the routers, controllers, components, or pages they import.
    """
    def _rank(path: str) -> tuple[int, str]:
        low = path.replace("\\", "/").lower()
        name = Path(low).name
        if layer_key in ("backend_core", "config"):
            if (
                name in (
                    "requirements.txt", "package.json", "pom.xml",
                    "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
                    "go.mod", "cargo.toml", "composer.json",
                )
                or name.endswith(".csproj")
            ):
                return (0, path)
            if name in ("config.py", "database.py", "db.py", "db.js", "settings.py", ".env.example", "application.properties", "application.yml", "application.yaml"):
                return (1, path)
            if "/models/" in f"/{low}" or "/model/" in f"/{low}" or "/entities/" in f"/{low}" or "/entity/" in f"/{low}" or name.endswith(("models.py", "entities.py", "entities.js", "models.go")):
                return (2, path)
            if "/schemas/" in f"/{low}" or "/dto/" in f"/{low}" or name.endswith("schemas.py"):
                return (3, path)
            return (4, path)
        if layer_key == "backend_entry":
            # Entry-point / root module aggregators MUST come after routers & controllers
            if name in ("main.py", "app.py", "server.js", "server.ts", "main.ts", "main.rs", "main.go", "program.cs") or name.endswith(("application.java", "app.module.ts")):
                return (9, path)
            if name in ("urls.py", "routes.py", "api.php") and "/config/" in f"/{low}":
                return (8, path)
            if name.endswith(".module.ts"):
                return (7, path)
            return (1, path)
        if layer_key == "frontend_core":
            if name in ("package.json", "angular.json", "tsconfig.json"):
                return (0, path)
            if name in ("vite.config.js", "vite.config.ts", "next.config.js", "next.config.mjs", "next.config.ts", "svelte.config.js", "tailwind.config.js", "postcss.config.js"):
                return (1, path)
            if name in ("index.html", "app.html"):
                return (2, path)
            if "/api/" in f"/{low}" or "/services/" in f"/{low}" or name in ("api.js", "api.ts", "client.js", "client.ts"):
                return (3, path)
            if "/context/" in f"/{low}" or "/contexts/" in f"/{low}" or "/store/" in f"/{low}":
                return (4, path)
            if name in ("main.jsx", "main.tsx", "main.js", "main.ts", "layout.tsx", "layout.jsx", "_app.tsx", "_app.jsx"):
                return (9, path)
            return (5, path)
        if layer_key == "frontend_ui":
            # Root App components MUST come after styles, reusable components, and pages
            if low.endswith((".css", ".scss")):
                return (0, path)
            if "/components/" in f"/{low}" or "/lib/" in f"/{low}":
                return (1, path)
            if "/pages/" in f"/{low}" or "/views/" in f"/{low}" or "/routes/" in f"/{low}":
                return (2, path)
            if name in ("app.jsx", "app.tsx", "app.js", "app.ts", "app.vue", "app.svelte", "app.component.ts", "page.tsx", "page.jsx"):
                return (9, path)
            return (3, path)
        return (5, path)

    return sorted(targets, key=_rank)


def plan_generation_batches(
    blueprint: dict[str, Any],
    side: str,
    *,
    max_files: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Splits large project generation into logical, dependency-ordered layer batches
    for BOTH full-stack and single-stack projects so files are never truncated or omitted.
    """
    req_files = list((blueprint or {}).get("required_files") or [])
    if side == "backend":
        layer_order = [
            ("backend_core", "Backend core (config, DB, models, schemas, security, manifest)"),
            ("backend_services", "Backend services & business logic"),
            ("backend_entry", "Backend routes/controllers & application entry point"),
            ("config", "Root configuration, Docker, and environment templates"),
            ("tests", "Backend and project automated tests"),
        ]
        matching_all = [
            f for f in req_files
            if f.get("layer") in ("backend_core", "backend_services", "backend_entry", "config")
            or str(f.get("path") or "").startswith("backend/")
            or (f.get("layer") == "tests" and not str(f.get("path") or "").startswith("frontend/"))
        ]
    elif side == "frontend":
        layer_order = [
            ("frontend_core", "Frontend config, entry, API client & contexts"),
            ("frontend_ui", "Frontend components, pages, routing & App integration"),
            ("tests", "Frontend automated tests"),
        ]
        matching_all = [
            f for f in req_files
            if f.get("layer") in ("frontend_core", "frontend_ui")
            or str(f.get("path") or "").startswith("frontend/")
        ]
    else:
        layer_order = [
            ("config", "Project configuration, manifests, and environment templates"),
            ("backend_core", "Core modules, models, schemas, and data layer"),
            ("backend_services", "Services, pipelines, and business logic"),
            ("backend_entry", "Routes, controllers, CLI, and application entry point"),
            ("frontend_core", "Frontend config, entry, API client, and contexts"),
            ("frontend_ui", "Frontend components, pages, styling, and root app"),
            ("tests", "Automated tests"),
        ]
        matching_all = [f for f in req_files if f.get("layer") != "docs"]

    if not matching_all:
        return [{"key": f"{side}_all", "label": f"Complete {side} files", "target_files": [], "layers": []}]

    batches: list[dict[str, Any]] = []
    assigned: set[str] = set()
    for layer_key, label in layer_order:
        targets = [f["path"] for f in matching_all if f.get("layer") == layer_key]
        if targets:
            ordered = _dependency_sort_targets(layer_key, targets)
            assigned.update(ordered)
            batches.append({
                "key": layer_key,
                "label": label,
                "target_files": ordered,
                "layers": [layer_key],
            })
    leftover = [f["path"] for f in matching_all if f["path"] not in assigned]
    if leftover and batches:
        batches[-1]["target_files"].extend(leftover)
    elif leftover:
        batches.append({
            "key": f"{side}_all",
            "label": f"Complete {side} files",
            "target_files": leftover,
            "layers": [],
        })
    return _chunk_batch_targets(
        batches,
        max_files=max_files if max_files is not None else MAX_FILES_PER_BATCH,
    )


def compute_file_progress(
    required_paths: list[str],
    generated_files: dict[str, str],
    truncated_files: Optional[list[str]] = None,
) -> dict[str, list[str]]:
    """Tracks generated, missing, incomplete (truncated), and pending files cleanly."""
    trunc_set = set(truncated_files or [])
    req_set = list(dict.fromkeys(required_paths or []))
    generated = sorted(p for p in generated_files if p not in trunc_set and (generated_files[p] or "").strip())
    gen_set = set(generated)
    incomplete = sorted(trunc_set)
    missing = [p for p in req_set if p not in gen_set and p not in trunc_set]
    pending = sorted(set(missing) | trunc_set)
    return {
        "generated": generated,
        "missing": missing,
        "incomplete": incomplete,
        "pending": pending,
    }


def _format_blueprint_context(blueprint: dict[str, Any]) -> str:
    if not blueprint or not blueprint.get("required_files"):
        return str((blueprint or {}).get("raw_plan") or "")
    lines = ["STRUCTURED BLUEPRINT (follow exact paths, dependencies, and contracts):"]
    if blueprint.get("folders"):
        lines.append("Folders: " + ", ".join(blueprint["folders"]))
    if blueprint.get("entry_points"):
        lines.append("Entry points: " + json.dumps(blueprint["entry_points"]))
    deps = blueprint.get("dependencies") or {}
    if deps.get("python"):
        lines.append("Python dependencies (requirements.txt): " + ", ".join(deps["python"]))
    if deps.get("node"):
        lines.append("Node dependencies (package.json): " + ", ".join(deps["node"]))
    if deps.get("java"):
        lines.append("Java dependencies (pom.xml / build.gradle): " + ", ".join(deps["java"]))
    if blueprint.get("api_endpoints"):
        eps = ", ".join(f"{e.get('method', 'GET')} {e.get('path', '')}" for e in blueprint["api_endpoints"][:40])
        lines.append("API endpoints: " + eps)
    if blueprint.get("contracts"):
        lines.append("Integration contracts: " + " | ".join(blueprint["contracts"]))
    lines.append("Required files:")
    for f in blueprint["required_files"]:
        purpose = f" — {f['purpose']}" if f.get("purpose") else ""
        lines.append(f"  - [{f.get('layer', '')}] {f['path']}{purpose}")
    return "\n".join(lines)


def _interface_priority(path: str) -> tuple[int, str]:
    """Prioritizes API routes, controllers, schemas, models, and clients over utility files."""
    low = path.replace("\\", "/").lower()
    if any(k in f"/{low}" for k in ("/routers/", "/routes/", "/controllers/", "/controller/", "/handlers/", "/endpoints/")):
        return (0, path)
    if any(k in f"/{low}" for k in ("/schemas/", "/dto/", "/api/", "/services/")):
        return (1, path)
    if any(k in f"/{low}" for k in ("/models/", "/model/", "/entities/", "/entity/")):
        return (2, path)
    if Path(low).name in ("main.py", "app.py", "server.js", "server.ts", "main.ts", "main.rs", "main.go", "program.cs", "api.js", "api.ts", "client.js", "client.ts"):
        return (3, path)
    return (4, path)


def _extract_express_mount_prefixes(
    existing_file_contents: Optional[dict[str, str]],
) -> dict[str, str]:
    """Maps resolved Express router file paths to their mounted URL prefix (e.g. '/api/students')."""
    if not existing_file_contents:
        return {}
    file_set = set(existing_file_contents.keys())
    mounts: dict[str, str] = {}
    for src_path, content in existing_file_contents.items():
        if Path(src_path).suffix.lower() not in (".js", ".ts", ".mjs", ".cjs"):
            continue
        text = content or ""
        if ".use(" not in text:
            continue
        imported: dict[str, str] = {}
        for var, spec in re.findall(
            r"""\bimport\s+([A-Za-z_$][\w$]*)\s+from\s+["'](\.[^"']+)["']""",
            text,
        ):
            tgt = resolve_relative_js_module(src_path, spec, file_set)
            if tgt:
                imported[var] = tgt
        for raw_names, spec in re.findall(
            r"""\bimport\s*\{([^}]+)\}\s*from\s+["'](\.[^"']+)["']""",
            text,
        ):
            tgt = resolve_relative_js_module(src_path, spec, file_set)
            if not tgt:
                continue
            for item in raw_names.split(","):
                parts = re.split(r"\s+as\s+", item.strip(), maxsplit=1)
                local = (parts[1] if len(parts) == 2 else parts[0]).strip()
                if local:
                    imported[local] = tgt
        for var, spec in re.findall(
            r"""\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*require\(\s*["'](\.[^"']+)["']\s*\)""",
            text,
        ):
            tgt = resolve_relative_js_module(src_path, spec, file_set)
            if tgt:
                imported[var] = tgt
        # Direct inline app.use('/api/foo', require('./routes/foo'))
        for prefix, spec in re.findall(
            r"""\b(?:app|router)\.use\(\s*["'](/[^"']*)["']\s*,\s*(?:[^)]*,\s*)?require\(\s*["'](\.[^"']+)["']\s*\)""",
            text,
        ):
            tgt = resolve_relative_js_module(src_path, spec, file_set)
            if tgt and tgt not in mounts:
                mounts[tgt] = prefix.rstrip("/") or "/"
        # Variable app.use('/api/foo', [middleware...,] studentRouter)
        for prefix, arg_tail in re.findall(
            r"""\b(?:app|router)\.use\(\s*["'](/[^"']*)["']\s*,\s*([^)]+)\)""",
            text,
        ):
            norm_pfx = prefix.rstrip("/") or "/"
            for tok in re.findall(r"\b([A-Za-z_$][\w$]*)\b", arg_tail):
                if tok in imported and imported[tok] not in mounts:
                    mounts[imported[tok]] = norm_pfx
    return mounts


def _summarize_existing_interfaces(
    existing_file_contents: Optional[dict[str, str]],
    *,
    max_chars: int = 9000,
) -> str:
    """Extracts compact endpoint, request/response schema, typed field, method, and export
    contracts from already-generated files.

    Prioritizes route/controller/schema/model files so frontend and entry batches never
    miss endpoint contracts due to budget truncation.
    """
    if not existing_file_contents:
        return ""
    express_mounts = _extract_express_mount_prefixes(existing_file_contents)
    lines: list[str] = []
    used = 0
    omitted_count = 0
    budget_hit = False
    for path in sorted(existing_file_contents.keys(), key=_interface_priority):
        content = existing_file_contents[path] or ""
        ext = Path(path).suffix.lower()
        summary = ""

        if ext == ".java":
            cls_m = re.search(r"\b(?:public\s+)?(?:class|interface|enum|record)\s+([A-Za-z_]\w*)", content)
            typed_fields = [
                f"{fname}: {ftype.strip()}"
                for ftype, fname in re.findall(
                    r"(?:^|(?<=[{;]))\s*(?:private|protected|public)\s+(?:final\s+)?([A-Za-z0-9_<>,\[\]]+)\s+([a-zA-Z_]\w*)\s*(?:=|;)",
                    content,
                    re.MULTILINE,
                )
            ]
            methods = re.findall(
                r"^\s*(?:public\s+|protected\s+)?(?:static\s+)?([A-Za-z0-9_<>,\[\]]+)\s+([a-zA-Z_]\w*)\s*\(([^)]*)\)\s*(?:\{|;|throws)",
                content,
                re.MULTILINE,
            )
            base_m = re.search(r'@RequestMapping\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']', content)
            base_p = base_m.group(1).rstrip("/") if base_m else ""
            sb_routes = []
            for verb, rpath in re.findall(
                r'@(Get|Post|Put|Delete|Patch)Mapping(?:\(\s*(?:value\s*=\s*)?["\']([^"\']*)["\'])?',
                content,
            ):
                full_p = (base_p + ("/" + rpath.lstrip("/") if rpath else "")) or "/"
                sb_routes.append(f"{verb.upper()} {full_p}")
            kw = {"if", "for", "while", "switch", "catch", "new", "return"}
            m_list = [f"{nm}({args.strip()[:48]}) -> {ret.strip()}" for ret, nm, args in methods if nm not in kw]
            parts = []
            if cls_m:
                parts.append(f"type={cls_m.group(1)}")
            if typed_fields:
                parts.append("fields=[" + ", ".join(list(dict.fromkeys(typed_fields))[:16]) + "]")
            if sb_routes:
                parts.append("endpoints=[" + ", ".join(list(dict.fromkeys(sb_routes))[:16]) + "]")
            if m_list:
                parts.append("methods=[" + ", ".join(list(dict.fromkeys(m_list))[:20]) + "]")
            if parts:
                summary = "; ".join(parts)

        elif ext == ".py":
            py_routes: list[str] = []
            pfx_m = re.search(r'APIRouter\(\s*[^)]*prefix\s*=\s*["\']([^"\']+)["\']', content)
            pfx = pfx_m.group(1).rstrip("/") if pfx_m else ""
            try:
                tree = ast.parse(content, filename=path)
                cls_items = []
                fn_items = []
                var_items: list[str] = []
                model_fields: list[str] = []
                def _fmt_py_sig(fn_node: ast.FunctionDef | ast.AsyncFunctionDef, *, is_method: bool = False) -> str:
                    arg_parts: list[str] = []
                    pos_args = list(fn_node.args.args)
                    if is_method and pos_args and pos_args[0].arg in ("self", "cls"):
                        pos_args = pos_args[1:]
                    for a in pos_args[:8]:
                        if a.annotation is not None:
                            try:
                                arg_parts.append(f"{a.arg}: {ast.unparse(a.annotation)}")
                            except Exception:
                                arg_parts.append(a.arg)
                        else:
                            arg_parts.append(a.arg)
                    for a in fn_node.args.kwonlyargs[:4]:
                        arg_parts.append(a.arg)
                    return f"{fn_node.name}({', '.join(arg_parts)})"

                for node in tree.body:
                    if isinstance(node, ast.Assign):
                        for tgt in node.targets:
                            if isinstance(tgt, ast.Name) and not tgt.id.startswith("__"):
                                var_items.append(tgt.id)
                    elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                        if not node.target.id.startswith("__"):
                            var_items.append(node.target.id)
                    elif isinstance(node, ast.ClassDef):
                        ms = [
                            _fmt_py_sig(n, is_method=True)
                            for n in node.body
                            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("__")
                        ]
                        ann_fields = []
                        for n in node.body:
                            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                                try:
                                    ftype = ast.unparse(n.annotation) if n.annotation is not None else "Any"
                                except Exception:
                                    ftype = "Any"
                                ann_fields.append(f"{n.target.id}: {ftype}")
                        if ann_fields:
                            model_fields.append(f"{node.name}{{{', '.join(ann_fields[:12])}}}")
                        cls_items.append(f"{node.name}[{'; '.join(ms[:10])}]" if ms else node.name)
                    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        fn_items.append(_fmt_py_sig(node, is_method=False))
                        # Extract FastAPI / Flask route decorators with request/response types
                        for dec in node.decorator_list:
                            if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr.lower() in ("get", "post", "put", "delete", "patch"):
                                verb = dec.func.attr.upper()
                                rpath = ""
                                if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                                    rpath = dec.args[0].value
                                full_p = (pfx + ("/" + rpath.lstrip("/") if rpath else "")) or "/"
                                req_args = []
                                for arg in node.args.args:
                                    if arg.arg in ("self", "db", "session", "request", "response", "current_user"):
                                        continue
                                    if arg.annotation is not None:
                                        try:
                                            req_args.append(f"{arg.arg}: {ast.unparse(arg.annotation)}")
                                        except Exception:
                                            req_args.append(arg.arg)
                                resp_model = ""
                                for kw in dec.keywords:
                                    if kw.arg == "response_model":
                                        try:
                                            resp_model = ast.unparse(kw.value)
                                        except Exception:
                                            resp_model = ""
                                if not resp_model and node.returns is not None:
                                    try:
                                        resp_model = ast.unparse(node.returns)
                                    except Exception:
                                        resp_model = ""
                                sig = f"{verb} {full_p}"
                                if req_args:
                                    sig += f"({', '.join(req_args[:4])})"
                                if resp_model:
                                    sig += f" -> {resp_model}"
                                py_routes.append(sig)
                for rpath in re.findall(r'path\(\s*["\']([^"\']+)["\']', content):
                    if rpath.startswith("api/") or "/" in rpath:
                        py_routes.append(f"ROUTE /{rpath.lstrip('/')}")
                parts = []
                if cls_items:
                    parts.append("classes=[" + ", ".join(cls_items[:12]) + "]")
                if var_items:
                    parts.append("vars=[" + ", ".join(list(dict.fromkeys(var_items))[:12]) + "]")
                if model_fields:
                    parts.append("schemas=[" + "; ".join(model_fields[:10]) + "]")
                if py_routes:
                    parts.append("endpoints=[" + ", ".join(list(dict.fromkeys(py_routes))[:16]) + "]")
                if fn_items:
                    parts.append("defs=[" + ", ".join(fn_items[:14]) + "]")
                if parts:
                    summary = "; ".join(parts)
            except SyntaxError:
                for verb, rpath in re.findall(
                    r'@\w+\.(get|post|put|delete|patch)\(\s*["\']([^"\']*)["\']',
                    content,
                    re.IGNORECASE,
                ):
                    full_p = (pfx + ("/" + rpath.lstrip("/") if rpath else "")) or "/"
                    py_routes.append(f"{verb.upper()} {full_p}")
                if py_routes:
                    summary = "endpoints=[" + ", ".join(list(dict.fromkeys(py_routes))[:16]) + "]"

        elif ext in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
            named = re.findall(
                r"\bexport\s+(?:async\s+)?(?:function|class|const|let|var)\s+([A-Za-z_$][\w$]*)",
                content,
            )
            braced = []
            for blk in re.findall(r"\bexport\s*\{([^}]+)\}", content):
                for part in blk.split(","):
                    tok = part.strip().split()[-1] if part.strip() else ""
                    if tok:
                        braced.append(tok)
            # Capture Axios baseURL & response unwrapping convention
            axios_info: list[str] = []
            ax_m = re.search(
                r"""(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*axios\.create\(\s*\{[\s\S]{0,240}?baseURL\s*:\s*[`"']([^`"']+)[`"']""",
                content,
            )
            if ax_m:
                ax_var, ax_base = ax_m.group(1), ax_m.group(2).rstrip("/")
                axios_info.append(f"axiosBaseURL='{ax_base}'")
                if re.search(r"\.then\(\s*\w+\s*=>\s*\w+\.data\b|return\s+\w+\.data\b", content):
                    axios_info.append("returns=data")
                else:
                    axios_info.append("returns=AxiosResponse(use .data)")
            # Capture exported object-literal service methods (balanced braces so `${id}` inside templates never truncates)
            obj_services: list[str] = []
            def _extract_obj_keys(body_text: str) -> list[str]:
                keys = re.findall(r"(?m)^\s*([A-Za-z_$][\w$]*)\s*:\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>", body_text)
                if not keys:
                    keys = re.findall(r"(?:^|[,{\s])([A-Za-z_$][\w$]*)\s*:\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>", body_text)
                if not keys:
                    keys = re.findall(r"(?:^|[,{\s])(?:async\s+)?([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{", body_text)
                return list(dict.fromkeys(keys))[:10]
            for om in re.finditer(r"\bexport\s+const\s+([A-Za-z_$][\w$]*)\s*=\s*\{", content):
                obj_name = om.group(1)
                start_idx = om.end()
                depth = 1
                idx = start_idx
                while idx < len(content) and depth > 0 and (idx - start_idx) < 2000:
                    ch = content[idx]
                    if ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                    idx += 1
                obj_body = content[start_idx : idx - 1] if depth == 0 else ""
                if not obj_body:
                    continue
                meths = _extract_obj_keys(obj_body)
                if meths:
                    obj_services.append(f"{obj_name}.{{{', '.join(meths)}}}")
            def_obj_m = re.search(r"\bexport\s+default\s*\{", content)
            if def_obj_m:
                start_idx = def_obj_m.end()
                depth = 1
                idx = start_idx
                while idx < len(content) and depth > 0 and (idx - start_idx) < 2000:
                    ch = content[idx]
                    if ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                    idx += 1
                obj_body = content[start_idx : idx - 1] if depth == 0 else ""
                meths = _extract_obj_keys(obj_body) if obj_body else []
                if meths:
                    obj_services.append(f"default.{{{', '.join(meths)}}}")
            ts_ifaces = []
            for iname, body in re.findall(r"\bexport\s+interface\s+([A-Za-z_]\w*)\s*\{([^}]{0,260})\}", content, re.S):
                flds = ", ".join(
                    f"{fn}: {ft.strip()}"
                    for fn, ft in re.findall(r"([A-Za-z_]\w*\??)\s*:\s*([^;\n,]+)", body)
                )
                ts_ifaces.append(f"{iname}{{{flds[:120]}}}")
            mount_pfx = express_mounts.get(path, "")
            ex_routes = []
            for verb, rpath in re.findall(
                r'\b(?:app|router)\.(get|post|put|delete|patch)\(\s*["\']([^"\']+)["\']',
                content,
                re.IGNORECASE,
            ):
                if mount_pfx and mount_pfx != "/" and not rpath.startswith(mount_pfx):
                    full_r = mount_pfx + ("" if rpath in ("", "/") else ("/" + rpath.lstrip("/")))
                else:
                    full_r = rpath
                ex_routes.append(f"{verb.upper()} {full_r}")
            # NestJS @Controller + @Get/@Post/@Put/@Delete/@Patch
            nest_ctrl_m = re.search(r'@Controller\(\s*["\']?([^"\')]*)["\']?\s*\)', content)
            if nest_ctrl_m:
                ctrl_base = "/" + nest_ctrl_m.group(1).strip("/")
                for verb, rpath in re.findall(
                    r'@(Get|Post|Put|Delete|Patch)\(\s*(?:["\']([^"\']*)["\'])?\s*\)',
                    content,
                ):
                    full_p = (ctrl_base.rstrip("/") + ("/" + rpath.lstrip("/") if rpath else "")) or "/"
                    ex_routes.append(f"{verb.upper()} {full_p}")
            has_default = bool(re.search(r"\bexport\s+default\b", content))
            default_sym_m = re.search(
                r"\bexport\s+default\s+(?:async\s+)?(?:function\*?|class)\s+([A-Za-z_$][\w$]*)",
                content,
            ) or re.search(
                r"\bexport\s+default\s+([A-Za-z_$][\w$]*)\s*(?:;|$)",
                content,
                re.MULTILINE,
            )
            default_sym = default_sym_m.group(1) if default_sym_m else None
            exports = list(dict.fromkeys(named + braced))
            parts = []
            if has_default:
                if default_sym and default_sym not in ("function", "class", "async", "new"):
                    parts.append(f"default={default_sym}")
                elif def_obj_m:
                    parts.append("default={object}")
                else:
                    parts.append("default export")
            if exports:
                parts.append("named=[" + ", ".join(exports[:18]) + "]")
            if obj_services:
                parts.append("serviceMethods=[" + "; ".join(obj_services[:10]) + "]")
            if axios_info:
                parts.append("; ".join(axios_info))
            if ts_ifaces:
                parts.append("types=[" + "; ".join(ts_ifaces[:8]) + "]")
            if ex_routes:
                parts.append("endpoints=[" + ", ".join(list(dict.fromkeys(ex_routes))[:16]) + "]")
            if parts:
                summary = "; ".join(parts)

        elif ext == ".go":
            structs = []
            for sname, body in re.findall(r"\btype\s+([A-Za-z_]\w*)\s+struct\s*\{([^}]{0,260})\}", content, re.S):
                flds = ", ".join(
                    f"{ln.split()[0]}: {ln.split()[1]}"
                    for ln in (x.strip() for x in body.splitlines())
                    if len(ln.split()) >= 2 and not ln.startswith("//")
                )
                structs.append(f"{sname}{{{flds[:120]}}}")
            go_routes = [
                f"{verb.upper()} {rpath}"
                for verb, rpath in re.findall(r'\.(GET|POST|PUT|DELETE|PATCH|Get|Post|Put|Delete|Patch)\(\s*["\']([^"\']+)["\']', content)
            ] + [f"HANDLE {rpath}" for rpath in re.findall(r'HandleFunc\(\s*["\']([^"\']+)["\']', content)]
            parts = []
            if structs:
                parts.append("structs=[" + "; ".join(structs[:8]) + "]")
            if go_routes:
                parts.append("endpoints=[" + ", ".join(list(dict.fromkeys(go_routes))[:16]) + "]")
            if parts:
                summary = "; ".join(parts)

        elif ext == ".rs":
            structs = [
                f"{sn}{{{', '.join(f'{fn}: {ft.strip()}' for fn, ft in re.findall(r'(?:pub\s+)?([a-z_]\w*)\s*:\s*([^,\n]+)', body))[:120]}}}"
                for sn, body in re.findall(r"\b(?:pub\s+)?struct\s+([A-Za-z_]\w*)\s*\{([^}]{0,260})\}", content, re.S)
            ]
            rs_routes = [f"ROUTE {rp}" for rp in re.findall(r'\.route\(\s*["\']([^"\']+)["\']', content)] + [
                f"{v.upper()} {rp}" for v, rp in re.findall(r'#\[(get|post|put|delete|patch)\(\s*["\']([^"\']+)["\']', content)
            ]
            parts = []
            if structs:
                parts.append("structs=[" + "; ".join(structs[:8]) + "]")
            if rs_routes:
                parts.append("endpoints=[" + ", ".join(list(dict.fromkeys(rs_routes))[:16]) + "]")
            if parts:
                summary = "; ".join(parts)

        elif ext == ".cs":
            cs_types = re.findall(r"\bpublic\s+(?:class|record|interface)\s+([A-Za-z_]\w*)", content)
            cs_props = [
                f"{pn}: {pt.strip()}"
                for pt, pn in re.findall(r"\bpublic\s+([A-Za-z0-9_<>?\[\]]+)\s+([A-Z]\w*)\s*\{\s*get;", content)
            ]
            ctrl_m = re.search(r'\[Route\(\s*["\']([^"\']+)["\']\s*\)\]', content)
            base_cs = "/" + ctrl_m.group(1).strip("/") if ctrl_m else ""
            cs_routes = []
            for verb, rp in re.findall(r'\[Http(Get|Post|Put|Delete|Patch)(?:\(\s*["\']([^"\']*)["\']\s*\))?\]', content):
                full_p = (base_cs.rstrip("/") + ("/" + rp.lstrip("/") if rp else "")) or "/"
                cs_routes.append(f"{verb.upper()} {full_p}")
            parts = []
            if cs_types:
                parts.append("types=[" + ", ".join(list(dict.fromkeys(cs_types))[:8]) + "]")
            if cs_props:
                parts.append("props=[" + ", ".join(list(dict.fromkeys(cs_props))[:12]) + "]")
            if cs_routes:
                parts.append("endpoints=[" + ", ".join(list(dict.fromkeys(cs_routes))[:16]) + "]")
            if parts:
                summary = "; ".join(parts)

        elif ext in (".vue", ".svelte"):
            props = re.findall(r"defineProps<\s*\{([^}]+)\}\s*>", content)
            svelte_props = re.findall(r"\bexport\s+let\s+([A-Za-z_]\w*)", content)
            if props or svelte_props:
                summary = f"component props=[{', '.join(svelte_props[:10] + [p.strip()[:80] for p in props[:1]])}]"
            else:
                summary = "component (default export)"

        if summary:
            line = f"  - {path}: {summary}"
            if budget_hit or (used + len(line) + 1 > max_chars):
                budget_hit = True
                omitted_count += 1
                continue
            lines.append(line)
            used += len(line) + 1

    if omitted_count > 0:
        full_suffix = f"  ... (+{omitted_count} more file interface(s) omitted for budget)"
        short_suffix = f"  ... (+{omitted_count} omitted)"
        # Pop lowest-priority trailing lines if needed so the omission marker always fits
        # without ever evicting the single highest-priority entry.
        while len(lines) > 1 and (used + len(short_suffix) + 1 > max_chars):
            dropped = lines.pop()
            used -= len(dropped) + 1
            omitted_count += 1
            full_suffix = f"  ... (+{omitted_count} more file interface(s) omitted for budget)"
            short_suffix = f"  ... (+{omitted_count} omitted)"
        if lines:
            if used + len(full_suffix) + 1 <= max_chars:
                lines.append(full_suffix)
            elif used + len(short_suffix) + 1 <= max_chars:
                lines.append(short_suffix)
        else:
            chosen = full_suffix if len(full_suffix) <= max_chars else short_suffix
            lines.append(chosen[: max(int(max_chars), 1)])

    if not lines:
        return ""
    return (
        "\nEXACT INTERFACES OF ALREADY-GENERATED FILES (ONLY reference these exact fields, methods, and exports):\n"
        + "\n".join(lines)
        + "\n"
    )


def build_batch_prompt(
    goal: str,
    stack: dict[str, Any],
    blueprint: dict[str, Any],
    batch: dict[str, Any],
    *,
    existing_files: list[str],
    existing_file_contents: Optional[dict[str, str]] = None,
    base_rules: str = "",
) -> str:
    targets = batch.get("target_files") or []
    target_block = (
        "Generate ONLY these target files for this batch:\n"
        + "\n".join(f"- {p}" for p in targets)
        if targets
        else "Generate all required files for this stage."
    )
    bkey = batch.get("key")
    bkey_low = str(bkey or "").lower()
    priority_paths: list[str] = []
    if existing_files:
        if bkey_low.startswith("frontend"):
            priority_paths = [
                p for p in existing_files
                if any(k in f"/{p.replace(chr(92), '/').lower()}" for k in (
                    "/services/", "/contexts/", "/context/", "/controllers/", "/controller/",
                    "/routers/", "/routes/", "/schemas/", "/models/", "/model/",
                ))
            ]
        elif bkey_low.startswith("backend"):
            priority_paths = [
                p for p in existing_files
                if p.replace("\\", "/").lower().startswith("backend/")
            ]
    existing_block = (
        "\nAlready generated complete files (DO NOT regenerate or overwrite):\n"
        + format_budgeted_file_list(existing_files, priority_paths=priority_paths, max_chars=3000)
        if existing_files
        else ""
    )
    iface_block = _summarize_existing_interfaces(existing_file_contents)
    layer_rules = ""
    if bkey_low.startswith("backend_core"):
        py_import_rule = (
            "- For FastAPI/Python apps under `backend/`, import internal modules relative to `backend/` "
            "(use `from app.database import ...`, `from app.config import ...` — NEVER `from backend.app...`).\n"
            if str(stack.get("backend") or "").lower() == "fastapi"
            else ""
        )
        layer_rules = (
            "\n- Keep `database.py` strictly independent of ORM model imports (do NOT import `app.models` or `entities` inside `database.py` or `init_db()` there, to avoid circular imports).\n"
            "- Models import `Base` from `database.py`, never the reverse.\n"
            f"{py_import_rule}"
        )
    elif bkey_low.startswith("backend_services"):
        be_kind = str(stack.get("backend") or "").lower()
        if be_kind == "spring-boot":
            layer_rules = (
                "\n- Every entity getter/setter/field you call MUST match the exact fields defined in the model classes above.\n"
                "- Implement EVERY repository/service method that controllers will invoke (including search/CRUD/count methods).\n"
                "- Guard nullable string fields before calling `.toLowerCase()` or string methods in search/filter queries.\n"
            )
        elif be_kind == "fastapi":
            layer_rules = (
                "\n- Import internal modules relative to `backend/` (use `from app.*` — NEVER `from backend.app.*`).\n"
                "- Every symbol you import from `config.py`, `database.py`, `models/`, or `schemas/` MUST match the exact names defined above.\n"
                "- Implement EVERY service function that routers/controllers will invoke, including complete CRUD functions (`list`/`get`/`create`/`update`/`delete`) for every requested domain module — never leave a module with only list/create.\n"
                "- Every field passed into SQLAlchemy model constructors (including via `**schema.dict()` / `**schema.model_dump()`) MUST match an exact column defined on that ORM model class above.\n"
            )
    elif bkey_low.startswith("backend_entry"):
        py_entry_rule = (
            "- For FastAPI/Python apps under `backend/`, import internal modules relative to `backend/` "
            "(use `from app.*` — NEVER `from backend.app.*`) because uvicorn runs with working directory `backend/`.\n"
            "- Match EVERY imported symbol and keyword argument to the exact names/signatures in the interface summary above (e.g., do not import `engine`, `settings`, or `DomainService` if the file defines `get_engine()`, `get_settings()`, or module functions; do not pass `bookmark=` when the parameter is `data=`).\n"
            "- In `CORSMiddleware`, set `allow_origin_regex=r\"^https?://(localhost|127\\.0\\.0\\.1)(:\\d+)?$\"` alongside `allow_origins` so dynamic local preview ports work without CORS errors.\n"
            if str(stack.get("backend") or "").lower() == "fastapi"
            else ""
        )
        layer_rules = (
            "\n- Register EVERY router/controller in the entry-point file (e.g., `app.include_router(...)` in `main.py`).\n"
            "- Import and wire every generated service into its corresponding route/controller.\n"
            "- Implement complete CRUD endpoints (`POST`, `GET`, `PUT`/`PATCH`, `DELETE`) in every requested domain module router/controller — never leave a module router with only a single POST or GET route.\n"
            "- For SQLAlchemy apps, explicitly import all ORM models in `main.py` (or a dedicated init module) right before calling `Base.metadata.create_all(bind=engine)`.\n"
            f"{py_entry_rule}"
            "- For Spring Boot apps, ONLY call methods on services/repositories/entities that actually exist above with exact matching signatures.\n"
            "- For Spring Boot controllers, annotate `@RequestBody` create/update parameters with `@Valid` when entities use validation annotations, and map missing-record errors to HTTP 404 (via `ResponseEntity.notFound()` or a `@RestControllerAdvice` handler) rather than returning 500.\n"
            "- For Spring Boot `application.properties`, use env-overridable datasource settings (e.g., `${SPRING_DATASOURCE_URL:...}`) so the app can run standalone without hardcoding an unreachable localhost DB.\n"
        )
    elif bkey in ("frontend_core", "frontend_ui") or bkey_low.startswith("frontend_"):
        layer_rules = (
            "\n- Wire EVERY generated component, page, and context provider into `App.jsx` / router / layout.\n"
            "- Match ALL frontend API call paths, HTTP methods, and JSON request/response field names EXACTLY to the backend endpoints & models summarized above.\n"
            "- Match default vs named imports EXACTLY to the interface summary above (e.g., if a file shows `default=api; named=[studentService]`, import `{ studentService }` — NEVER default-import `studentService`).\n"
            "- Every `service.method()` called in a page/component MUST exist on that exported service object in `services/api.js` (and cover every backend endpoint used by the UI, such as count/search/CRUD).\n"
            "- Every method exported from `services/api.js` MUST be called by at least one UI component/page (omit unused exports).\n"
            "- Every domain module CRUD component/page MUST include a create `<form onSubmit={...}>` calling the create API, list rendering from the GET API, edit/update action calling PUT/PATCH, delete action calling DELETE, AND explicit `loading`, `error`, and empty-list UI states.\n"
            "- Always `import React from 'react'` if using `React.lazy`, `React.memo`, `React.Fragment`, or any `React.*` API.\n"
            "- ONLY import named symbols that are actually exported by the referenced files above.\n"
        )
    effective_base_rules = base_rules
    if not effective_base_rules:
        bkey_low = str(bkey or "").lower()
        inferred_side = (
            "backend"
            if bkey_low.startswith("backend")
            else ("frontend" if bkey_low.startswith("frontend") else "project")
        )
        effective_base_rules = get_stack_rules(stack, inferred_side, goal=goal)
    return (
        f"STAGE: {batch.get('label', bkey)}\n"
        f"Goal: {goal}\n\n"
        f"{_stack_summary(stack)}\n\n"
        f"{_format_blueprint_context(blueprint)}\n\n"
        f"{target_block}\n"
        f"{existing_block}"
        f"{iface_block}\n\n"
        "STRICT RULES:\n"
        "- Prefix EVERY file with:\n"
        "=== FILE: relative/path.ext ===\n"
        "```lang\n<complete working code>\n```\n"
        "=== END FILE ===\n"
        "- Every code fence MUST be closed. Zero TODOs, zero placeholders.\n"
        "- Declare every imported third-party package in requirements.txt / package.json.\n"
        f"{layer_rules}"
        f"{effective_base_rules}"
    )


def format_budgeted_file_list(
    existing_files: list[str],
    *,
    priority_paths: Optional[list[str]] = None,
    max_chars: int = 3000,
) -> str:
    """Formats file paths within a strict character budget, prioritizing relevant paths first.

    Never exceeds ``max_chars`` and avoids arbitrary alphabetical [:40] truncation.
    """
    budget = max(int(max_chars or 3000), 64)
    all_unique = list(dict.fromkeys(str(p).strip() for p in (existing_files or []) if str(p or "").strip()))
    if not all_unique:
        return "- none"

    prio_set = {str(p).strip() for p in (priority_paths or []) if str(p or "").strip()}
    prio_sorted = [p for p in all_unique if p in prio_set]
    rest_sorted = sorted(p for p in all_unique if p not in prio_set)
    ordered = prio_sorted + rest_sorted

    lines: list[str] = []
    used = 0
    omitted = 0
    for idx, p in enumerate(ordered):
        line = f"- {p}"
        add_len = len(line) + (1 if lines else 0)
        # Reserve small room for omission suffix if more files follow
        remaining_after = len(ordered) - idx - 1
        reserve = 56 if remaining_after > 0 else 0
        if used + add_len + reserve > budget:
            omitted = len(ordered) - idx
            break
        lines.append(line)
        used += add_len

    if omitted > 0:
        suffix = f"... (+{omitted} more file(s) omitted for budget)"
        if lines:
            if used + 1 + len(suffix) <= budget:
                lines.append(suffix)
        else:
            lines.append(suffix[:budget])
    return "\n".join(lines) if lines else "- none"


def build_continuation_prompt(
    goal: str,
    *,
    missing_files: list[str],
    existing_files: list[str],
    truncated_files: Optional[list[str]] = None,
    blueprint: Optional[dict[str, Any]] = None,
    max_existing_chars: int = 3000,
) -> str:
    need = list(dict.fromkeys(list(truncated_files or []) + list(missing_files or [])))
    # Prioritize same-layer / same-directory paths as the pending targets so relevant files survive budgeting
    need_dirs = {str(Path(p).parent).replace("\\", "/") for p in need if p}
    need_prefixes = {
        p.split("/", 1)[0] for p in need if "/" in p
    }
    prio = [
        p for p in existing_files
        if str(Path(p).parent).replace("\\", "/") in need_dirs
        or (("/" in p) and p.split("/", 1)[0] in need_prefixes)
    ]
    existing_block = format_budgeted_file_list(
        existing_files,
        priority_paths=prio,
        max_chars=max_existing_chars,
    )
    bp_txt = f"\n{_format_blueprint_context(blueprint)}\n" if blueprint and blueprint.get("required_files") else ""
    return (
        f"CONTINUATION FOR: {goal}\n\n"
        "A previous generation batch was truncated or omitted required files.\n"
        "Already saved complete files (DO NOT regenerate or overwrite these):\n"
        + existing_block
        + "\n\nGenerate ONLY these missing or incomplete files in full:\n"
        + "\n".join(f"- {p}" for p in need[:25])
        + bp_txt
        + "\nSTRICT RULES:\n"
        "- Prefix EVERY file with === FILE: relative/path.ext ===, wrapped in a CLOSED code fence, followed by === END FILE ===.\n"
        "- Zero TODOs, zero placeholders. Ensure imports match the already saved files.\n"
    )


def _norm_bp_path(path: str) -> str:
    return (path or "").replace("\\", "/").strip().lstrip("/")


def _merge_blueprints(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Merges two parsed blueprints without duplicating file paths, folders, deps, or endpoints."""
    merged_files: list[dict[str, str]] = []
    by_path: dict[str, dict[str, str]] = {}
    for src in (base, incoming):
        for item in (src or {}).get("required_files") or []:
            p = _norm_bp_path(item.get("path") or "") if isinstance(item, dict) else ""
            if not p:
                continue
            entry = {
                "path": p,
                "layer": item.get("layer") or infer_layer_for_path(p),
                "purpose": str(item.get("purpose") or "")[:180],
            }
            if p in by_path:
                if entry["purpose"] and not by_path[p]["purpose"]:
                    by_path[p]["purpose"] = entry["purpose"]
                continue
            by_path[p] = entry
            merged_files.append(entry)

    folders: list[str] = []
    seen_folders: set[str] = set()
    for src in (base, incoming):
        for f in (src or {}).get("folders") or []:
            nf = _norm_bp_path(str(f)).rstrip("/")
            if nf and nf not in seen_folders:
                seen_folders.add(nf)
                folders.append(nf)

    py_deps: list[str] = []
    node_deps: list[str] = []
    for src in (base, incoming):
        deps = (src or {}).get("dependencies") or {}
        for d in deps.get("python") or []:
            ds = str(d).strip()
            if ds and ds not in py_deps:
                py_deps.append(ds)
        for d in deps.get("node") or []:
            ds = str(d).strip()
            if ds and ds not in node_deps:
                node_deps.append(ds)

    entry_points: dict[str, str] = {}
    for src in (base, incoming):
        for k, v in ((src or {}).get("entry_points") or {}).items():
            nv = _norm_bp_path(str(v))
            if nv:
                entry_points[str(k)] = nv

    api_endpoints: list[dict[str, str]] = []
    seen_eps: set[tuple[str, str]] = set()
    for src in (base, incoming):
        for ep in (src or {}).get("api_endpoints") or []:
            if not isinstance(ep, dict) or not ep.get("path"):
                continue
            key = (str(ep.get("method") or "GET").upper(), str(ep["path"]))
            if key not in seen_eps:
                seen_eps.add(key)
                api_endpoints.append({"method": key[0], "path": key[1]})

    contracts: list[str] = []
    for src in (base, incoming):
        for c in (src or {}).get("contracts") or []:
            cs = str(c).strip()
            if cs and cs not in contracts:
                contracts.append(cs)

    raw_plan = (incoming or {}).get("raw_plan") or (base or {}).get("raw_plan") or ""
    return {
        "folders": folders,
        "required_files": merged_files,
        "dependencies": {"python": py_deps, "node": node_deps},
        "entry_points": entry_points,
        "api_endpoints": api_endpoints,
        "contracts": contracts,
        "raw_plan": raw_plan,
    }


def validate_blueprint_for_stack(
    blueprint: dict[str, Any],
    stack: dict[str, Any],
    *,
    goal: str = "",
    requirements: Optional[ProjectRequirements] = None,
) -> dict[str, Any]:
    """Deterministically validates a structured project blueprint against the detected stack
    and (when ``goal`` or ``requirements`` is provided) structured requested modules, pages,
    split authentication capabilities, and build tool rules.
    """
    bp = blueprint if isinstance(blueprint, dict) else {}
    req_items = [f for f in (bp.get("required_files") or []) if isinstance(f, dict) and f.get("path")]
    paths = [_norm_bp_path(f["path"]) for f in req_items]
    low_paths = [p.lower() for p in paths]
    names = {Path(p).name.lower() for p in paths}
    entry_points = {
        str(k): _norm_bp_path(str(v))
        for k, v in (bp.get("entry_points") or {}).items()
        if isinstance(v, str) and v.strip()
    }

    has_backend = bool(stack.get("has_backend"))
    has_frontend = bool(stack.get("has_frontend"))
    backend = str(stack.get("backend") or "").lower()
    frontend = str(stack.get("frontend") or "").lower()
    databases = list(stack.get("databases") or [])
    is_fullstack = bool(stack.get("is_fullstack") or (has_backend and has_frontend))

    missing_categories: list[str] = []
    missing_files: list[dict[str, str]] = []
    missing_entry_points: dict[str, str] = {}
    recommended_categories: list[str] = []
    issues: list[str] = []

    def _add_missing(category: str, path: str, layer: str, purpose: str, issue: str) -> None:
        if category not in missing_categories:
            missing_categories.append(category)
        if not any(_norm_bp_path(m["path"]) == path for m in missing_files) and path not in paths:
            missing_files.append({"path": path, "layer": layer, "purpose": purpose})
        issues.append(issue)

    be_prefix = "backend/" if (is_fullstack or any(lp.startswith("backend/") for lp in low_paths)) else ""
    fe_prefix = "frontend/" if (is_fullstack or any(lp.startswith("frontend/") for lp in low_paths)) else ""

    inferred_be_entry: Optional[str] = None
    inferred_fe_entry: Optional[str] = None

    # --- Backend rules ---
    if has_backend:
        if backend in ("fastapi", "flask", "django") or (not backend and "python" in (stack.get("languages") or [])):
            has_be_manifest = any(
                Path(lp).name in ("requirements.txt", "pyproject.toml", "pipfile")
                and (not be_prefix or lp.startswith("backend/"))
                for lp in low_paths
            )
            if not has_be_manifest:
                _add_missing(
                    "backend_manifest",
                    f"{be_prefix}requirements.txt",
                    "backend_core",
                    "Python backend dependency manifest",
                    f"Missing Python dependency manifest ({be_prefix}requirements.txt).",
                )

            be_entry_candidates = [
                p for p, lp in zip(paths, low_paths)
                if Path(lp).name in ("main.py", "app.py", "run.py", "manage.py", "asgi.py", "wsgi.py")
                and (not be_prefix or lp.startswith("backend/"))
            ]
            if be_entry_candidates:
                inferred_be_entry = be_entry_candidates[0]
            else:
                inferred_be_entry = (
                    f"{be_prefix}manage.py"
                    if backend == "django"
                    else f"{be_prefix}run.py"
                    if backend == "flask"
                    else f"{be_prefix}app/main.py"
                )
                _add_missing(
                    "backend_entrypoint",
                    inferred_be_entry,
                    "backend_entry",
                    f"{backend or 'Python'} application entry point and router registration",
                    f"Missing backend entry point ({inferred_be_entry}).",
                )

            if databases:
                has_db = any(
                    Path(lp).name in ("database.py", "db.py", "session.py", "models.py")
                    or "/database/" in f"/{lp}"
                    or "/db/" in f"/{lp}"
                    for lp in low_paths
                )
                if not has_db:
                    _add_missing(
                        "database_config",
                        f"{be_prefix}app/database.py",
                        "backend_core",
                        f"Database configuration and initialization ({', '.join(databases)})",
                        f"Missing database configuration/initialization module ({be_prefix}app/database.py).",
                    )

            if backend == "fastapi" and is_fullstack:
                has_routers = any(
                    (
                        "/routers/" in f"/{lp}"
                        or "/routes/" in f"/{lp}"
                        or "/endpoints/" in f"/{lp}"
                        or Path(lp).name in ("routes.py", "routers.py")
                    )
                    and lp.endswith(".py")
                    for lp in low_paths
                )
                if not has_routers:
                    _add_missing(
                        "backend_routers",
                        f"{be_prefix}app/routers/api.py",
                        "backend_entry",
                        "API route handlers registered in main.py",
                        f"Missing backend API router module(s) under {be_prefix}app/routers/ or routes/.",
                    )

                has_services = any(
                    ("/services/" in f"/{lp}" or "/service/" in f"/{lp}") and lp.endswith(".py")
                    for lp in low_paths
                )
                if not has_services:
                    _add_missing(
                        "backend_services",
                        f"{be_prefix}app/services/app_service.py",
                        "backend_services",
                        "Backend business logic and data-access services",
                        f"Missing backend service layer module(s) under {be_prefix}app/services/.",
                    )

                # Advisory architectural categories passed into targeted planner correction
                if not any("/models/" in f"/{lp}" or Path(lp).name == "models.py" for lp in low_paths):
                    recommended_categories.append("backend_models")
                if not any("/schemas/" in f"/{lp}" or Path(lp).name == "schemas.py" for lp in low_paths):
                    recommended_categories.append("backend_schemas")

        elif backend == "express":
            has_ex_manifest = any(
                Path(lp).name == "package.json" and (not be_prefix or lp.startswith("backend/"))
                for lp in low_paths
            )
            if not has_ex_manifest:
                _add_missing(
                    "backend_manifest",
                    f"{be_prefix}package.json",
                    "backend_core",
                    "Express backend dependency manifest",
                    f"Missing Express dependency manifest ({be_prefix}package.json).",
                )
            be_entry_candidates = [
                p for p, lp in zip(paths, low_paths)
                if Path(lp).name in ("server.js", "app.js", "index.js", "server.ts", "app.ts")
                and (not be_prefix or lp.startswith("backend/"))
            ]
            if be_entry_candidates:
                inferred_be_entry = be_entry_candidates[0]
            else:
                inferred_be_entry = f"{be_prefix}server.js"
                _add_missing(
                    "backend_entrypoint",
                    inferred_be_entry,
                    "backend_entry",
                    "Express server entry point",
                    f"Missing Express entry point ({inferred_be_entry}).",
                )

        elif backend == "go-http":
            has_go_manifest = any(Path(lp).name == "go.mod" for lp in low_paths)
            if not has_go_manifest:
                _add_missing(
                    "backend_manifest",
                    f"{be_prefix}go.mod",
                    "backend_core",
                    "Go module manifest",
                    f"Missing Go module manifest ({be_prefix}go.mod).",
                )
            go_entry_candidates = [
                p for p, lp in zip(paths, low_paths)
                if Path(lp).name == "main.go" and (not be_prefix or lp.startswith("backend/"))
            ]
            if go_entry_candidates:
                inferred_be_entry = go_entry_candidates[0]
            else:
                inferred_be_entry = f"{be_prefix}cmd/server/main.go"
                _add_missing(
                    "backend_entrypoint",
                    inferred_be_entry,
                    "backend_entry",
                    "Go HTTP server entry point",
                    f"Missing Go entry point ({inferred_be_entry}).",
                )

        elif backend == "laravel":
            has_php_manifest = any(Path(lp).name == "composer.json" for lp in low_paths)
            if not has_php_manifest:
                _add_missing(
                    "backend_manifest",
                    f"{be_prefix}composer.json",
                    "backend_core",
                    "PHP Composer manifest for Laravel",
                    f"Missing PHP manifest ({be_prefix}composer.json).",
                )
            php_entry_candidates = [
                p for p, lp in zip(paths, low_paths)
                if lp.endswith(("routes/api.php", "public/index.php", "artisan"))
            ]
            if php_entry_candidates:
                inferred_be_entry = php_entry_candidates[0]
            else:
                inferred_be_entry = f"{be_prefix}routes/api.php"
                _add_missing(
                    "backend_entrypoint",
                    inferred_be_entry,
                    "backend_entry",
                    "Laravel API routes entry point",
                    f"Missing Laravel routes entry point ({inferred_be_entry}).",
                )

        elif backend == "spring-boot":
            pref_tool = str(stack.get("build_tool") or "").lower()
            excl_tool = bool(stack.get("build_tool_exclusive"))
            has_gradle = any(Path(lp).name in ("build.gradle", "build.gradle.kts") for lp in low_paths)
            has_maven = any(Path(lp).name == "pom.xml" for lp in low_paths)
            if pref_tool == "gradle":
                if not has_gradle:
                    _add_missing(
                        "backend_manifest",
                        f"{be_prefix}build.gradle",
                        "backend_core",
                        "Gradle build descriptor for Spring Boot",
                        f"Missing Gradle build manifest ({be_prefix}build.gradle).",
                    )
                if excl_tool and has_maven:
                    if "disallowed_build_file" not in missing_categories:
                        missing_categories.append("disallowed_build_file")
                    issues.append("Remove pom.xml — user requested Gradle only.")
            else:
                if not (has_maven or has_gradle):
                    _add_missing(
                        "backend_manifest",
                        f"{be_prefix}pom.xml",
                        "backend_core",
                        "Maven build descriptor for Spring Boot",
                        f"Missing Spring Boot build manifest ({be_prefix}pom.xml).",
                    )
                if excl_tool and pref_tool == "maven" and has_gradle:
                    if "disallowed_build_file" not in missing_categories:
                        missing_categories.append("disallowed_build_file")
                    issues.append("Remove build.gradle — user requested Maven only.")
            sb_entry_candidates = [p for p, lp in zip(paths, low_paths) if lp.endswith("application.java")]
            if sb_entry_candidates:
                inferred_be_entry = sb_entry_candidates[0]
            else:
                inferred_be_entry = f"{be_prefix}src/main/java/com/app/Application.java"
                _add_missing(
                    "backend_entrypoint",
                    inferred_be_entry,
                    "backend_entry",
                    "Spring Boot @SpringBootApplication entry point",
                    "Missing Spring Boot Application.java entry point.",
                )
            if is_fullstack:
                has_sb_service = any(
                    ("/service/" in f"/{lp}" or "/services/" in f"/{lp}" or lp.endswith("service.java"))
                    and lp.endswith(".java")
                    for lp in low_paths
                )
                if not has_sb_service:
                    _add_missing(
                        "backend_services",
                        f"{be_prefix}src/main/java/com/app/service/DomainService.java",
                        "backend_services",
                        "Spring Boot service layer",
                        f"Missing Spring Boot service layer under {be_prefix}src/main/java/.../service/.",
                    )

        elif backend == "nestjs":
            has_nest_manifest = any(
                Path(lp).name == "package.json" and (not be_prefix or lp.startswith("backend/"))
                for lp in low_paths
            )
            if not has_nest_manifest:
                _add_missing(
                    "backend_manifest",
                    f"{be_prefix}package.json",
                    "backend_core",
                    "NestJS backend dependency manifest",
                    f"Missing NestJS dependency manifest ({be_prefix}package.json).",
                )
            nest_entry_candidates = [
                p for p, lp in zip(paths, low_paths)
                if Path(lp).name in ("main.ts", "main.js") and (not be_prefix or lp.startswith("backend/"))
            ]
            if nest_entry_candidates:
                inferred_be_entry = nest_entry_candidates[0]
            else:
                inferred_be_entry = f"{be_prefix}src/main.ts"
                _add_missing(
                    "backend_entrypoint",
                    inferred_be_entry,
                    "backend_entry",
                    "NestJS application bootstrap entry point",
                    f"Missing NestJS entry point ({inferred_be_entry}).",
                )
            if not any(lp.endswith("app.module.ts") or lp.endswith(".module.ts") for lp in low_paths):
                _add_missing(
                    "backend_module",
                    f"{be_prefix}src/app.module.ts",
                    "backend_entry",
                    "NestJS root AppModule",
                    f"Missing NestJS root module ({be_prefix}src/app.module.ts).",
                )

        elif backend == "rust-web":
            has_cargo = any(Path(lp).name == "cargo.toml" for lp in low_paths)
            if not has_cargo:
                _add_missing(
                    "backend_manifest",
                    f"{be_prefix}Cargo.toml",
                    "backend_core",
                    "Rust Cargo package manifest",
                    f"Missing Rust manifest ({be_prefix}Cargo.toml).",
                )
            rs_entry_candidates = [
                p for p, lp in zip(paths, low_paths)
                if Path(lp).name == "main.rs" and (not be_prefix or lp.startswith("backend/"))
            ]
            if rs_entry_candidates:
                inferred_be_entry = rs_entry_candidates[0]
            else:
                inferred_be_entry = f"{be_prefix}src/main.rs"
                _add_missing(
                    "backend_entrypoint",
                    inferred_be_entry,
                    "backend_entry",
                    "Rust web server entry point",
                    f"Missing Rust entry point ({inferred_be_entry}).",
                )

        elif backend == "aspnet-core":
            has_csproj = any(lp.endswith(".csproj") for lp in low_paths)
            if not has_csproj:
                _add_missing(
                    "backend_manifest",
                    f"{be_prefix}App.csproj",
                    "backend_core",
                    "ASP.NET Core project file",
                    f"Missing ASP.NET Core project manifest ({be_prefix}App.csproj).",
                )
            cs_entry_candidates = [
                p for p, lp in zip(paths, low_paths)
                if Path(lp).name == "program.cs" and (not be_prefix or lp.startswith("backend/"))
            ]
            if cs_entry_candidates:
                inferred_be_entry = cs_entry_candidates[0]
            else:
                inferred_be_entry = f"{be_prefix}Program.cs"
                _add_missing(
                    "backend_entrypoint",
                    inferred_be_entry,
                    "backend_entry",
                    "ASP.NET Core host and endpoint bootstrap",
                    f"Missing ASP.NET Core entry point ({inferred_be_entry}).",
                )

    # --- Frontend rules ---
    if has_frontend and frontend == "html-css-js":
        if "index.html" not in names:
            inferred_fe_entry = f"{fe_prefix}index.html"
            _add_missing(
                "frontend_entrypoint",
                inferred_fe_entry,
                "frontend_core",
                "HTML5 entry document",
                f"Missing HTML entry point ({inferred_fe_entry}).",
            )
        else:
            inferred_fe_entry = next(p for p, lp in zip(paths, low_paths) if Path(lp).name == "index.html")
    elif has_frontend:
        has_fe_manifest = any(
            Path(lp).name == "package.json" and (not fe_prefix or lp.startswith("frontend/"))
            for lp in low_paths
        )
        if not has_fe_manifest:
            _add_missing(
                "frontend_manifest",
                f"{fe_prefix}package.json",
                "frontend_core",
                f"{frontend} npm dependencies and build scripts",
                f"Missing frontend manifest ({fe_prefix}package.json).",
            )

        if frontend == "nextjs":
            next_entries = [
                p for p, lp in zip(paths, low_paths)
                if Path(lp).name in ("layout.tsx", "layout.jsx", "layout.js", "_app.tsx", "_app.jsx", "_app.js")
                and (not fe_prefix or lp.startswith("frontend/"))
            ]
            if next_entries:
                inferred_fe_entry = next_entries[0]
            else:
                inferred_fe_entry = f"{fe_prefix}src/app/layout.tsx"
                _add_missing(
                    "frontend_entrypoint",
                    inferred_fe_entry,
                    "frontend_core",
                    "Next.js root layout",
                    f"Missing Next.js layout entry point ({inferred_fe_entry}).",
                )
            has_next_page = any(
                Path(lp).name in ("page.tsx", "page.jsx", "page.js", "index.tsx", "index.jsx", "index.js")
                and ("/app/" in f"/{lp}" or "/pages/" in f"/{lp}")
                and (not fe_prefix or lp.startswith("frontend/"))
                for lp in low_paths
            )
            if not has_next_page:
                _add_missing(
                    "frontend_page",
                    f"{fe_prefix}src/app/page.tsx",
                    "frontend_ui",
                    "Next.js home page",
                    f"Missing Next.js root page ({fe_prefix}src/app/page.tsx).",
                )
            if is_fullstack and not any(
                ("/api/" in f"/{lp}" or "/services/" in f"/{lp}" or "/lib/" in f"/{lp}" or Path(lp).name in ("api.ts", "api.js", "client.ts", "client.js"))
                and (not fe_prefix or lp.startswith("frontend/"))
                for lp in low_paths
            ):
                _add_missing(
                    "frontend_api_client",
                    f"{fe_prefix}src/lib/api.ts",
                    "frontend_core",
                    "HTTP API client matching backend endpoints",
                    f"Missing Next.js API client ({fe_prefix}src/lib/api.ts).",
                )

        elif frontend == "vue":
            vue_entries = [
                p for p, lp in zip(paths, low_paths)
                if Path(lp).name in ("main.js", "main.ts")
                and (not fe_prefix or lp.startswith("frontend/"))
            ]
            if vue_entries:
                inferred_fe_entry = vue_entries[0]
            else:
                inferred_fe_entry = f"{fe_prefix}src/main.js"
                _add_missing(
                    "frontend_entrypoint",
                    inferred_fe_entry,
                    "frontend_core",
                    "Vue application entry point",
                    f"Missing Vue entry point ({inferred_fe_entry}).",
                )
            if not any(Path(lp).name == "app.vue" and (not fe_prefix or lp.startswith("frontend/")) for lp in low_paths):
                _add_missing(
                    "frontend_app",
                    f"{fe_prefix}src/App.vue",
                    "frontend_ui",
                    "Root Vue component",
                    f"Missing root Vue component ({fe_prefix}src/App.vue).",
                )
            if is_fullstack:
                if not any(("/api/" in f"/{lp}" or "/services/" in f"/{lp}" or Path(lp).name in ("api.js", "api.ts")) and (not fe_prefix or lp.startswith("frontend/")) for lp in low_paths):
                    _add_missing(
                        "frontend_api_client",
                        f"{fe_prefix}src/services/api.js",
                        "frontend_core",
                        "HTTP API client matching backend endpoints",
                        f"Missing Vue API client ({fe_prefix}src/services/api.js).",
                    )
                if not any(("/components/" in f"/{lp}" or "/views/" in f"/{lp}" or "/pages/" in f"/{lp}") and (not fe_prefix or lp.startswith("frontend/")) for lp in low_paths):
                    _add_missing(
                        "frontend_ui_components",
                        f"{fe_prefix}src/components/AppView.vue",
                        "frontend_ui",
                        "Vue UI components wired into App.vue",
                        f"Missing Vue components or views under {fe_prefix}src/components/ or views/.",
                    )

        elif frontend == "angular":
            if not any(Path(lp).name == "angular.json" and (not fe_prefix or lp.startswith("frontend/")) for lp in low_paths):
                _add_missing(
                    "angular_config",
                    f"{fe_prefix}angular.json",
                    "frontend_core",
                    "Angular workspace configuration",
                    f"Missing Angular config ({fe_prefix}angular.json).",
                )
            ng_entries = [
                p for p, lp in zip(paths, low_paths)
                if Path(lp).name == "main.ts" and (not fe_prefix or lp.startswith("frontend/"))
            ]
            if ng_entries:
                inferred_fe_entry = ng_entries[0]
            else:
                inferred_fe_entry = f"{fe_prefix}src/main.ts"
                _add_missing(
                    "frontend_entrypoint",
                    inferred_fe_entry,
                    "frontend_core",
                    "Angular bootstrap entry point",
                    f"Missing Angular entry point ({inferred_fe_entry}).",
                )
            if not any(lp.endswith("app.component.ts") and (not fe_prefix or lp.startswith("frontend/")) for lp in low_paths):
                _add_missing(
                    "frontend_app",
                    f"{fe_prefix}src/app/app.component.ts",
                    "frontend_ui",
                    "Root Angular component",
                    f"Missing root Angular component ({fe_prefix}src/app/app.component.ts).",
                )
            if is_fullstack and not any(
                ("/services/" in f"/{lp}" or lp.endswith(".service.ts"))
                and (not fe_prefix or lp.startswith("frontend/"))
                for lp in low_paths
            ):
                _add_missing(
                    "frontend_api_client",
                    f"{fe_prefix}src/app/services/api.service.ts",
                    "frontend_core",
                    "Angular HTTP API service",
                    f"Missing Angular API service ({fe_prefix}src/app/services/api.service.ts).",
                )

        elif frontend == "svelte":
            sv_entries = [
                p for p, lp in zip(paths, low_paths)
                if Path(lp).name in ("main.js", "main.ts", "+layout.svelte", "app.html")
                and (not fe_prefix or lp.startswith("frontend/"))
            ]
            if sv_entries:
                inferred_fe_entry = sv_entries[0]
            else:
                inferred_fe_entry = f"{fe_prefix}src/main.js"
                _add_missing(
                    "frontend_entrypoint",
                    inferred_fe_entry,
                    "frontend_core",
                    "Svelte application entry point",
                    f"Missing Svelte entry point ({inferred_fe_entry}).",
                )
            if not any(
                Path(lp).name in ("app.svelte", "+page.svelte")
                and (not fe_prefix or lp.startswith("frontend/"))
                for lp in low_paths
            ):
                _add_missing(
                    "frontend_app",
                    f"{fe_prefix}src/App.svelte",
                    "frontend_ui",
                    "Root Svelte component",
                    f"Missing root Svelte component ({fe_prefix}src/App.svelte).",
                )
            if is_fullstack and not any(
                ("/api/" in f"/{lp}" or "/services/" in f"/{lp}" or "/lib/" in f"/{lp}")
                and (not fe_prefix or lp.startswith("frontend/"))
                for lp in low_paths
            ):
                _add_missing(
                    "frontend_api_client",
                    f"{fe_prefix}src/lib/api.js",
                    "frontend_core",
                    "Svelte HTTP API client",
                    f"Missing Svelte API client ({fe_prefix}src/lib/api.js).",
                )

        elif frontend in ("react-vite", "react", ""):
            fe_entry_candidates = [
                p for p, lp in zip(paths, low_paths)
                if Path(lp).name in ("main.jsx", "main.tsx", "main.js", "main.ts", "index.jsx", "index.tsx")
                and (not fe_prefix or lp.startswith("frontend/"))
            ]
            if fe_entry_candidates:
                inferred_fe_entry = fe_entry_candidates[0]
            else:
                inferred_fe_entry = f"{fe_prefix}src/main.jsx"
                _add_missing(
                    "frontend_entrypoint",
                    inferred_fe_entry,
                    "frontend_core",
                    "Frontend React root entry point",
                    f"Missing frontend entry point ({inferred_fe_entry}).",
                )

            has_app = any(
                Path(lp).name in ("app.jsx", "app.tsx", "app.js", "app.ts")
                and (not fe_prefix or lp.startswith("frontend/"))
                for lp in low_paths
            )
            if not has_app:
                _add_missing(
                    "frontend_app",
                    f"{fe_prefix}src/App.jsx",
                    "frontend_ui",
                    "Root application component and routing",
                    f"Missing root frontend application component ({fe_prefix}src/App.jsx).",
                )

            if is_fullstack:
                has_api_client = any(
                    (
                        "/api/" in f"/{lp}"
                        or "/services/" in f"/{lp}"
                        or Path(lp).name in ("api.js", "api.ts", "client.js", "client.ts")
                    )
                    and (not fe_prefix or lp.startswith("frontend/"))
                    for lp in low_paths
                )
                if not has_api_client:
                    _add_missing(
                        "frontend_api_client",
                        f"{fe_prefix}src/services/api.js",
                        "frontend_core",
                        "HTTP API client matching backend endpoints",
                        f"Missing frontend API client ({fe_prefix}src/services/api.js).",
                    )

                has_ui_layer = any(
                    ("/components/" in f"/{lp}" or "/pages/" in f"/{lp}")
                    and (not fe_prefix or lp.startswith("frontend/"))
                    for lp in low_paths
                )
                if not has_ui_layer:
                    _add_missing(
                        "frontend_ui_components",
                        f"{fe_prefix}src/components/AppView.jsx",
                        "frontend_ui",
                        "Frontend UI components/pages wired into App.jsx",
                        f"Missing frontend components or pages under {fe_prefix}src/components/ or pages/.",
                    )

                # Advisory architectural categories passed into targeted planner correction
                if f"{fe_prefix}index.html".lower() not in low_paths and "index.html" not in names:
                    recommended_categories.append("frontend_index_html")
                if not any("/pages/" in f"/{lp}" for lp in low_paths):
                    recommended_categories.append("frontend_pages")
                if not any("/context/" in f"/{lp}" or "/contexts/" in f"/{lp}" for lp in low_paths):
                    recommended_categories.append("frontend_contexts")
                if not any(lp.endswith(".css") for lp in low_paths):
                    recommended_categories.append("frontend_styling")

    # --- Entry-point map validation ---
    if has_backend:
        be_ep = entry_points.get("backend")
        if not be_ep:
            target = inferred_be_entry or (
                f"{be_prefix}app/main.py"
                if backend in ("fastapi", "flask", "django")
                else f"{be_prefix}server.js"
                if backend == "express"
                else f"{be_prefix}src/main.ts"
                if backend == "nestjs"
                else f"{be_prefix}src/main.rs"
                if backend == "rust-web"
                else f"{be_prefix}Program.cs"
                if backend == "aspnet-core"
                else f"{be_prefix}cmd/server/main.go"
                if backend == "go-http"
                else f"{be_prefix}routes/api.php"
                if backend == "laravel"
                else f"{be_prefix}src/main/java/com/app/Application.java"
                if backend == "spring-boot"
                else ""
            )
            if target:
                missing_entry_points["backend"] = target
                if "entry_points" not in missing_categories:
                    missing_categories.append("entry_points")
                issues.append(f"entry_points.backend is missing (expected {target}).")
        elif be_ep not in paths:
            missing_entry_points["backend"] = be_ep
            if "entry_points" not in missing_categories:
                missing_categories.append("entry_points")
            if not any(_norm_bp_path(m["path"]) == be_ep for m in missing_files):
                missing_files.append({
                    "path": be_ep,
                    "layer": infer_layer_for_path(be_ep),
                    "purpose": "Declared backend entry point",
                })
            issues.append(f"entry_points.backend ('{be_ep}') is not listed in required_files.")

    if has_frontend:
        fe_default_map = {
            "nextjs": f"{fe_prefix}src/app/layout.tsx",
            "vue": f"{fe_prefix}src/main.js",
            "angular": f"{fe_prefix}src/main.ts",
            "svelte": f"{fe_prefix}src/main.js",
            "html-css-js": f"{fe_prefix}index.html",
            "react-vite": f"{fe_prefix}src/main.jsx",
            "react": f"{fe_prefix}src/main.jsx",
        }
        fe_ep = entry_points.get("frontend")
        if not fe_ep:
            target = inferred_fe_entry or fe_default_map.get(frontend, "")
            if target:
                missing_entry_points["frontend"] = target
                if "entry_points" not in missing_categories:
                    missing_categories.append("entry_points")
                issues.append(f"entry_points.frontend is missing (expected {target}).")
        elif fe_ep not in paths:
            missing_entry_points["frontend"] = fe_ep
            if "entry_points" not in missing_categories:
                missing_categories.append("entry_points")
            if not any(_norm_bp_path(m["path"]) == fe_ep for m in missing_files):
                missing_files.append({
                    "path": fe_ep,
                    "layer": infer_layer_for_path(fe_ep),
                    "purpose": "Declared frontend entry point",
                })
            issues.append(f"entry_points.frontend ('{fe_ep}') is not listed in required_files.")

    if not req_items:
        if "required_files" not in missing_categories:
            missing_categories.append("required_files")
        issues.append("Blueprint required_files is empty.")

    # --- Full-stack folder separation check ---
    if is_fullstack and req_items:
        mixed_root = [
            p for p, lp in zip(paths, low_paths)
            if lp.startswith("src/") and not lp.startswith(("backend/", "frontend/"))
        ]
        if mixed_root:
            if "folder_separation" not in missing_categories:
                missing_categories.append("folder_separation")
            issues.append(
                "Backend and frontend files must be separated under backend/ and frontend/ (found root src/ path(s): "
                + ", ".join(mixed_root[:5])
                + ")."
            )

    # --- Requested domain-module coverage & vertical-slice validation ---
    missing_modules: list[str] = []
    missing_pages: list[str] = []
    missing_auth_capabilities: list[str] = []
    incomplete_slices: list[str] = []
    orphan_models: list[str] = []
    be_low = [
        lp for lp in low_paths
        if not lp.startswith("frontend/") and (lp.startswith("backend/") or lp.endswith((".py", ".java", ".go", ".rs", ".php", ".cs")))
    ]
    fe_low = [
        lp for lp in low_paths
        if lp.startswith("frontend/") or lp.endswith((".jsx", ".tsx", ".vue", ".svelte"))
    ]
    fe_meta_low = [
        (f"{_norm_bp_path(f['path'])} {f.get('purpose', '')}").lower()
        for f in req_items
        if _norm_bp_path(f["path"]).lower().startswith("frontend/")
        or _norm_bp_path(f["path"]).lower().endswith((".jsx", ".tsx", ".vue", ".svelte"))
    ]

    eff_reqs: Optional[ProjectRequirements] = requirements
    if eff_reqs is None and goal:
        eff_reqs = extract_structured_requirements(goal, stack)

    if (requirements is not None and not requirements.valid) or (
        not req_items and eff_reqs is not None and not eff_reqs.valid
    ):
        bad_reqs = requirements if (requirements is not None and not requirements.valid) else eff_reqs
        if "ambiguous_requirements" not in missing_categories:
            missing_categories.append("ambiguous_requirements")
        if bad_reqs is not None:
            issues.extend(bad_reqs.validation_issues)

    if goal or eff_reqs is not None:
        req_modules = (
            [{"label": m.label, "token": m.token} for m in eff_reqs.modules]
            if eff_reqs is not None
            else extract_requested_modules(goal)
        )
        req_auth_caps = list(eff_reqs.auth_capabilities) if eff_reqs is not None else []
        req_pages = list(eff_reqs.pages) if eff_reqs is not None else []

        if len(req_modules) >= 2:
            for mod in req_modules:
                tok = mod["token"]
                if tok in _BACKEND_OR_CROSS_CUTTING_MODULE_TOKENS:
                    continue
                match_toks = _module_match_tokens(mod.get("label", ""), tok)
                # Dashboard and frontend-only UI widgets have no standalone backend entity/router requirement
                if tok == "dashboard":
                    if has_frontend and not any(
                        "dashboard" in p or "home" in p for p in fe_low
                    ):
                        missing_modules.append(mod["label"])
                        issues.append(
                            f"Missing module '{mod['label']}' in frontend required_files."
                        )
                    continue
                if tok in _FRONTEND_ONLY_MODULE_TOKENS or (
                    len(match_toks) == 1 and match_toks[0] in _FRONTEND_ONLY_MODULE_TOKENS
                ):
                    fe_match_toks = list(dict.fromkeys(
                        match_toks + [
                            _singularize_module_word(w)
                            for w in re.findall(r"[A-Za-z0-9]+", mod.get("label", "").lower())
                            if len(w) >= 3 and w not in _MODULE_MODIFIER_WORDS and w not in _MODULE_STOPWORDS
                        ]
                    ))
                    if has_frontend and not any(
                        any(mt in p for mt in fe_match_toks) for p in fe_low
                    ):
                        missing_modules.append(mod["label"])
                        issues.append(
                            f"Missing module '{mod['label']}' in frontend required_files."
                        )
                    continue
                if tok == "auth":
                    if has_backend and backend == "spring-boot":
                        missing_auth_layers = []
                        if not any(("/model/" in f"/{p}" or "/entity/" in f"/{p}") and ("user" in p or "auth" in p) for p in be_low):
                            missing_auth_layers.append("model (User)")
                        if not any("userrepository" in p or "authrepository" in p for p in be_low):
                            missing_auth_layers.append("repository (UserRepository)")
                        if not any(("/controller/" in f"/{p}" or p.endswith("controller.java")) and ("auth" in p or "user" in p) for p in be_low):
                            missing_auth_layers.append("controller (AuthController)")
                        if missing_auth_layers:
                            incomplete_slices.append(f"{mod['label']} (missing backend: {', '.join(missing_auth_layers)})")
                            issues.append(
                                f"Incomplete backend authentication slice: missing {', '.join(missing_auth_layers)}."
                            )
                    if has_frontend and not any(
                        k in p for p in fe_low for k in ("auth", "login", "register", "signup")
                    ):
                        missing_modules.append(mod["label"])
                        issues.append(
                            f"Missing module '{mod['label']}' (login/register page or component) in frontend required_files."
                        )
                    continue
                be_matches = [p for p in be_low if any(mt in p for mt in match_toks)]
                fe_matches = [p for p in fe_low if any(mt in p for mt in match_toks)]
                be_ok = (not has_backend) or bool(be_matches)
                fe_ok = (not has_frontend) or bool(fe_matches)
                if not be_ok or not fe_ok:
                    missing_modules.append(mod["label"])
                    sides = []
                    if not be_ok:
                        sides.append("backend")
                    if not fe_ok:
                        sides.append("frontend")
                    issues.append(
                        f"Missing module '{mod['label']}' in {' & '.join(sides)} required_files."
                    )
                    continue
                # Full vertical-slice layer check for Spring Boot requested modules
                if has_backend and backend == "spring-boot":
                    missing_layers = []
                    if not any(("/model/" in f"/{p}" or "/entity/" in f"/{p}") for p in be_matches):
                        missing_layers.append("model")
                    if not any(("/repository/" in f"/{p}" or p.endswith("repository.java")) for p in be_matches):
                        missing_layers.append("repository")
                    if not any(("/service/" in f"/{p}" or p.endswith("service.java")) for p in be_matches):
                        missing_layers.append("service")
                    if not any(("/controller/" in f"/{p}" or p.endswith("controller.java")) for p in be_matches):
                        missing_layers.append("controller")
                    if missing_layers:
                        incomplete_slices.append(f"{mod['label']} (missing backend: {', '.join(missing_layers)})")
                        issues.append(
                            f"Incomplete backend vertical slice for '{mod['label']}': missing {', '.join(missing_layers)}."
                        )
            if missing_modules and "missing_modules" not in missing_categories:
                missing_categories.append("missing_modules")
            if incomplete_slices and "incomplete_slices" not in missing_categories:
                missing_categories.append("incomplete_slices")

        # Validate explicit requested frontend pages (e.g. Car Bidding: home, dashboard, services, about, contact)
        if has_frontend and req_pages:
            page_synonyms: dict[str, tuple[str, ...]] = {
                "home": ("home", "landing"),
                "dashboard": ("dashboard", "admin"),
                "services": ("service", "services"),
                "about": ("about",),
                "contact": ("contact",),
                "login": ("login", "signin", "auth"),
                "register": ("register", "signup"),
                "profile": ("profile",),
                "settings": ("settings",),
                "listings": ("listing", "cars", "catalog", "inventory"),
                "catalog": ("catalog", "listing"),
                "inventory": ("inventory", "listing"),
                "auctions": ("auction", "bidding"),
                "bidding": ("bidding", "bid", "auction"),
            }
            for pg in req_pages:
                syns = page_synonyms.get(pg, (pg,))
                if pg == "register":
                    # Check both path and purpose metadata so combined Login/Register pages satisfy honestly
                    ok = any(k in meta for meta in fe_meta_low for k in syns)
                elif pg == "home":
                    # Accept Next.js App Router root page (src/app/page.tsx) as home page
                    ok = any(k in p for p in fe_low for k in syns) or any(
                        bool(re.search(r"(?:^|/)(?:src/)?app/page\.(?:tsx|jsx|ts|js)$", p))
                        for p in fe_low
                    )
                else:
                    ok = any(k in p for p in fe_low for k in syns)
                if not ok:
                    missing_pages.append(pg)
                    issues.append(f"Missing requested frontend page '{pg}' in required_files.")
            if missing_pages and "missing_pages" not in missing_categories:
                missing_categories.append("missing_pages")

        # Validate separated auth capabilities (auth.login vs auth.register)
        if has_frontend and "auth.login" in req_auth_caps:
            if not any(k in p for p in fe_low for k in ("login", "signin", "auth")):
                missing_auth_capabilities.append("auth.login")
                if not any("auth.login" in iss or "Missing requested frontend page 'login'" in iss for iss in issues):
                    issues.append("Missing auth.login page/component in frontend required_files.")
        if has_frontend and "auth.register" in req_auth_caps:
            if not any(k in meta for meta in fe_meta_low for k in ("register", "signup")):
                missing_auth_capabilities.append("auth.register")
                if not any("auth.register" in iss or "Missing requested frontend page 'register'" in iss for iss in issues):
                    issues.append("Missing auth.register page/component in frontend required_files (Login alone does not satisfy registration).")
        if missing_auth_capabilities and "missing_auth_capabilities" not in missing_categories:
            missing_categories.append("missing_auth_capabilities")

        # Require Dashboard / Login page when explicitly requested on frontend
        if has_frontend and goal:
            goal_low = goal.lower()
            if re.search(r"\bdashboard\b", goal_low) and not any("dashboard" in p or "home" in p for p in fe_low):
                if not any("Dashboard" in iss for iss in issues):
                    issues.append("Missing frontend Dashboard page.")
            if re.search(r"\b(?:user\s+)?auth(?:entication)?\b|\blogin\b", goal_low) and has_backend and backend == "spring-boot":
                has_user_repo = any("userrepository" in p for p in be_low)
                has_auth_ctrl = any("authcontroller" in p or "auth" in Path(p).name for p in be_low if "/controller/" in f"/{p}" or "controller" in p)
                if not has_user_repo:
                    if "missing_dependencies" not in missing_categories:
                        missing_categories.append("missing_dependencies")
                    if not any("UserRepository" in iss for iss in issues):
                        issues.append("Missing UserRepository required for authentication.")
                if not has_auth_ctrl and not any("AuthController" in iss for iss in issues):
                    issues.append("Missing AuthController required for authentication.")

    # --- Orphan model & AuthController -> UserRepository checks ---
    if has_backend and backend == "spring-boot" and req_items:
        has_auth_ctrl_bp = any("authcontroller.java" in lp for lp in be_low)
        has_user_repo_bp = any("userrepository.java" in lp for lp in be_low)
        if has_auth_ctrl_bp and not has_user_repo_bp:
            if "missing_dependencies" not in missing_categories:
                missing_categories.append("missing_dependencies")
            if not any("UserRepository" in iss for iss in issues):
                issues.append("AuthController.java requires UserRepository.java in required_files.")

        generic_model_names = {"entity", "domain", "base", "item", "example", "user"}
        model_files = [
            p for p in be_low
            if ("/model/" in f"/{p}" or "/entity/" in f"/{p}") and p.endswith(".java")
        ]
        # Only enforce orphan check when there are specific domain models (skip minimal template blueprints)
        for mp in model_files:
            stem = Path(mp).stem.lower()
            if stem in generic_model_names:
                continue
            has_repo = any(stem in p and ("/repository/" in f"/{p}" or p.endswith("repository.java")) for p in be_low)
            has_ctrl = any(stem in p and ("/controller/" in f"/{p}" or p.endswith("controller.java")) for p in be_low)
            if not has_repo and not has_ctrl:
                orphan_models.append(mp)
                issues.append(f"Orphan model '{mp}' has no matching repository or controller in required_files.")
        if orphan_models and "orphan_models" not in missing_categories:
            missing_categories.append("orphan_models")

    return {
        "valid": not issues,
        "missing_categories": missing_categories,
        "missing_files": missing_files,
        "missing_entry_points": missing_entry_points,
        "missing_modules": missing_modules,
        "missing_pages": missing_pages,
        "missing_auth_capabilities": missing_auth_capabilities,
        "incomplete_slices": incomplete_slices,
        "orphan_models": orphan_models,
        "recommended_categories": recommended_categories,
        "issues": issues,
    }


_FAKE_TOKEN_RE = re.compile(
    r"""['"](?:dummy[-_]?token|mock[-_]?token|fake[-_]?token|test[-_]?token|static[-_]?token|placeholder[-_]?token)['"]""",
    re.IGNORECASE,
)
_PLAINTEXT_PW_EQ_RE = re.compile(
    r"""(?:getPassword\s*\(\s*\)\s*\.equals\s*\(|password\s*===?\s*[a-zA-Z_]\w*\.password|\.password\s*==\s*password)""",
    re.IGNORECASE,
)
_PW_ENCODER_RE = re.compile(
    r"""\b(?:BCryptPasswordEncoder|PasswordEncoder|Argon2PasswordEncoder|Pbkdf2PasswordEncoder|SCryptPasswordEncoder|bcrypt|argon2|pbkdf2|scrypt|passlib|CryptContext|generate_password_hash|check_password_hash|hashpw|checkpw)\b""",
    re.IGNORECASE,
)


def _norm_func_route(raw: str) -> str:
    r = re.sub(r"\$\{[^}]+\}", "{id}", str(raw or ""))
    r = re.sub(r"\{[^}]+\}", "{id}", r)
    r = re.sub(r"<[^>]+>", "{id}", r)
    r = re.sub(r":[A-Za-z_]\w*", "{id}", r)
    return "/" + r.split("?", 1)[0].strip("/")


def _extract_balanced_block(text: str, open_brace_idx: int) -> str:
    """Extracts the content inside a balanced {...} block starting at open_brace_idx."""
    if open_brace_idx < 0 or open_brace_idx >= len(text) or text[open_brace_idx] != "{":
        return ""
    depth = 0
    for i in range(open_brace_idx, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_idx + 1 : i]
    return text[open_brace_idx + 1 :]


def _extract_java_methods(content: str) -> list[dict[str, str]]:
    """Extracts Java method annotations, name, signature, and body for capability checks."""
    methods: list[dict[str, str]] = []
    pat = re.compile(
        r"((?:@[A-Za-z0-9_]+(?:\([^)]*\))?\s*)*)"
        r"\b(?:public|private|protected)\s+(?:static\s+)?[A-Za-z0-9_<>,\s\[\]?]+?\s+"
        r"([a-zA-Z_]\w*)\s*\(([^)]*)\)\s*(?:throws\s+[^{]+)?\{"
    )
    for m in pat.finditer(content or ""):
        ann = m.group(1) or ""
        name = m.group(2)
        body = _extract_balanced_block(content, m.end() - 1)
        methods.append({"annotations": ann, "name": name, "params": m.group(3) or "", "body": body})
    return methods


def _is_stub_body(body: str, lang: str) -> Optional[str]:
    """Returns a defect description if a method body is empty or a return-null/None stub."""
    cleaned = re.sub(r"//.*$|/\*[\s\S]*?\*/", "", body or "", flags=re.MULTILINE).strip()
    if lang == "python":
        cleaned = re.sub(r"#.*$", "", cleaned, flags=re.MULTILINE).strip()
        if not cleaned or cleaned == "pass" or cleaned == "...":
            return "empty method body"
        if re.fullmatch(r"return\s+None\s*", cleaned):
            return "return-None stub"
        return None
    if not cleaned:
        return "empty method body"
    if re.fullmatch(r"return\s+null\s*;?", cleaned):
        return "return-null stub"
    return None


def _collect_backend_routes_with_methods(backend_files: dict[str, str]) -> set[tuple[str, str]]:
    """Collects (HTTP_METHOD, normalized_path) pairs from Spring Boot, FastAPI, and Express files."""
    routes: set[tuple[str, str]] = set()
    for p, content in (backend_files or {}).items():
        if p.endswith(".java"):
            base_m = re.search(r'@RequestMapping\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']', content or "")
            base_p = base_m.group(1).rstrip("/") if base_m else ""
            for verb, rpath in re.findall(
                r'@(Get|Post|Put|Delete|Patch)Mapping(?:\(\s*(?:value\s*=\s*)?["\']([^"\']*)["\'])?',
                content or "",
            ):
                full = (base_p + ("/" + rpath.lstrip("/") if rpath else "")) or "/"
                if full.startswith("/api"):
                    routes.add((verb.upper(), _norm_func_route(full)))
        elif p.endswith(".py"):
            pfx_m = re.search(r'APIRouter\(\s*[^)]*prefix\s*=\s*["\']([^"\']+)["\']', content or "")
            pfx = pfx_m.group(1).rstrip("/") if pfx_m else ""
            for verb, rpath in re.findall(
                r'@\w+\.(get|post|put|delete|patch)\(\s*["\']([^"\']*)["\']',
                content or "",
                re.IGNORECASE,
            ):
                full = (pfx + ("/" + rpath.lstrip("/") if rpath else "")) or "/"
                if full.startswith("/api"):
                    routes.add((verb.upper(), _norm_func_route(full)))
        elif p.endswith((".js", ".ts", ".mjs", ".cjs")):
            for verb, rpath in re.findall(
                r'\b(?:app|router)\.(get|post|put|delete|patch)\(\s*["\'](/api[^"\']*)["\']',
                content or "",
                re.IGNORECASE,
            ):
                routes.add((verb.upper(), _norm_func_route(rpath)))
    return routes


def _extract_js_api_exports(frontend_files: dict[str, str]) -> list[dict[str, str]]:
    """Extracts exported API methods with HTTP verb and resolved path from api.js / api.ts / client.js."""
    exports: list[dict[str, str]] = []
    for p, content in sorted((frontend_files or {}).items()):
        low = p.lower()
        if not (("/services/" in f"/{low}" or "/api/" in f"/{low}" or Path(low).name in ("api.js", "api.ts", "client.js", "client.ts")) and low.endswith((".js", ".ts", ".mjs"))):
            continue
        text = content or ""
        base_m = re.search(r"""baseURL\s*:\s*[`"'](?:https?://[^/"']+)?(/api(?:/[a-zA-Z0-9_-]+)*)[`"']""", text)
        base_url = base_m.group(1).rstrip("/") if base_m else ""
        # Object-literal services: export const patientService = { getAll: () => api.get('/patients'), ... }
        for m in re.finditer(r"export\s+const\s+([A-Za-z_]\w*)\s*=\s*\{", text):
            svc_name = m.group(1)
            body = _extract_balanced_block(text, m.end() - 1)
            for prop, verb, raw_path in re.findall(
                r"""([A-Za-z_]\w*)\s*:\s*(?:async\s*)?\([^)]*\)\s*=>\s*[A-Za-z_]\w*\.(get|post|put|delete|patch)\(\s*[`"']([^`"']+)[`"']""",
                body,
                re.IGNORECASE,
            ):
                full_p = raw_path if raw_path.startswith("/api") else (f"{base_url}/{raw_path.lstrip('/')}" if base_url else raw_path)
                exports.append({
                    "file": p,
                    "symbol": f"{svc_name}.{prop}",
                    "object": svc_name,
                    "method_name": prop,
                    "http_method": verb.upper(),
                    "path": _norm_func_route(full_p),
                })
        # Standalone exported functions: export const getPatients = () => api.get('/patients')
        for fn_name, verb, raw_path in re.findall(
            r"""export\s+(?:const|let|function)\s+([A-Za-z_]\w*)\s*=?\s*(?:async\s*)?\([^)]*\)\s*(?:=>)?\s*\{?\s*(?:return\s+)?[A-Za-z_]\w*\.(get|post|put|delete|patch)\(\s*[`"']([^`"']+)[`"']""",
            text,
            re.IGNORECASE,
        ):
            full_p = raw_path if raw_path.startswith("/api") else (f"{base_url}/{raw_path.lstrip('/')}" if base_url else raw_path)
            exports.append({
                "file": p,
                "symbol": fn_name,
                "object": "",
                "method_name": fn_name,
                "http_method": verb.upper(),
                "path": _norm_func_route(full_p),
            })
    return exports


def _make_check_result(
    requirement: str,
    module: str,
    capability: str,
    source_files: list[str],
    status: str,
    reason: str,
) -> dict[str, Any]:
    return {
        "requirement": requirement,
        "module": module,
        "capability": capability,
        "source_files": sorted(dict.fromkeys(source_files)),
        "status": status,  # PASS | FAIL | NOT_VERIFIABLE
        "reason": reason,
    }


_JAVA_FAKE_WIRE_PREFIX_RE = re.compile(r"^(?:mock|fake|dummy|stub|noop|test)", re.IGNORECASE)
_JAVA_WIRE_DECL_RE = re.compile(
    r"\b([A-Za-z_]\w*(?:Service|Svc|Repository|Repo))\s+([A-Za-z_]\w*)\s*[;=,)]"
)
_JAVA_OBJECT_METHODS = frozenset(
    {"toString", "hashCode", "equals", "getClass", "notify", "notifyAll", "wait", "clone"}
)


def _java_method_calls_wired_collaborator(method_body: str, controller_text: str) -> bool:
    """Return True if a Java controller method invokes a declared, non-fake Service/Repository."""
    declared_names: set[str] = set()
    for type_name, var_name in _JAVA_WIRE_DECL_RE.findall(controller_text or ""):
        if _JAVA_FAKE_WIRE_PREFIX_RE.search(type_name) or _JAVA_FAKE_WIRE_PREFIX_RE.search(var_name):
            continue
        declared_names.add(var_name)
    if not declared_names:
        return False
    for target, method_name in re.findall(r"\b([A-Za-z_]\w*)\s*\.\s*([A-Za-z_]\w*)\s*\(", method_body or ""):
        if target in declared_names and method_name not in _JAVA_OBJECT_METHODS:
            return True
    return False


def validate_functional_requirements(
    files: dict[str, str],
    goal: str,
    stack: dict[str, Any],
    *,
    requirements: Optional[ProjectRequirements] = None,
) -> dict[str, Any]:
    """Performs source-code-level functional capability validation (P0-3).

    Inspects actual controller/service/repository/page/auth code rather than filenames:
    - Backend CRUD endpoints, non-empty bodies, return-null stubs, service/repo wiring.
    - Frontend CRUD forms/handlers/API calls and loading/error/empty states.
    - Authentication API usage, registration endpoint+UI, password hashing, password leak,
      protected routes, and hardcoded fake tokens.
    - Cross-file API verb+path alignment and unused exported API methods.
    """
    eff_stack = stack or detect_project_stack(goal)
    eff_reqs = requirements if requirements is not None else extract_structured_requirements(goal, eff_stack)
    has_backend = bool(eff_stack.get("has_backend"))
    has_frontend = bool(eff_stack.get("has_frontend"))
    backend_kind = str(eff_stack.get("backend") or "").lower()

    norm_files = {
        _norm_bp_path(p): (c or "")
        for p, c in (files or {}).items()
        if (c or "").strip() and not str(p).lower().endswith("verification_report.md")
    }
    be_files = {
        p: c for p, c in norm_files.items()
        if not p.startswith("frontend/") and (p.startswith("backend/") or p.endswith((".java", ".py", ".go", ".rs", ".php", ".cs")))
    }
    fe_files = {
        p: c for p, c in norm_files.items()
        if p.startswith("frontend/") or p.endswith((".jsx", ".tsx", ".vue", ".svelte"))
    }
    non_api_fe_text = "\n".join(
        c for p, c in fe_files.items()
        if not (("/services/" in f"/{p.lower()}" or "/api/" in f"/{p.lower()}") and p.lower().endswith((".js", ".ts", ".mjs")))
    )

    results: list[dict[str, Any]] = []
    affected_files: set[str] = set()

    def _record(req: str, mod: str, cap: str, src: list[str], status: str, reason: str) -> None:
        results.append(_make_check_result(req, mod, cap, src, status, reason))
        if status in ("FAIL", "NOT_VERIFIABLE"):
            for fp in src:
                affected_files.add(fp)

    # 1. Backend & Frontend CRUD validation per requested module
    be_supported = backend_kind in ("spring-boot", "fastapi", "flask", "express")
    for mod in eff_reqs.modules:
        tok = mod.token
        if tok in ("dashboard", "auth") or tok in _BACKEND_OR_CROSS_CUTTING_MODULE_TOKENS:
            continue
        match_toks = _module_match_tokens(mod.label, tok)
        is_frontend_only = tok in _FRONTEND_ONLY_MODULE_TOKENS or (
            len(match_toks) == 1 and match_toks[0] in _FRONTEND_ONLY_MODULE_TOKENS
        )
        req_ops = list(mod.crud_operations or eff_reqs.crud_operations.get(tok) or [])
        if not req_ops or tok in _FRONTEND_ONLY_MODULE_TOKENS:
            continue
        req_label = f"{mod.label} ({', '.join(req_ops)})"

        # --- Backend CRUD ---
        if has_backend and not is_frontend_only:
            ctrl_files = [
                p for p in be_files
                if any(mt in p.lower() for mt in match_toks) and (
                    "/controller/" in f"/{p.lower()}" or "/controllers/" in f"/{p.lower()}"
                    or "/routes/" in f"/{p.lower()}" or "/routers/" in f"/{p.lower()}"
                    or p.lower().endswith("controller.java")
                )
            ]
            svc_files = [
                p for p in be_files
                if any(mt in p.lower() for mt in match_toks) and (
                    "/service/" in f"/{p.lower()}" or "/services/" in f"/{p.lower()}"
                    or p.lower().endswith("service.java")
                )
            ]
            repo_files = [
                p for p in be_files
                if any(mt in p.lower() for mt in match_toks) and (
                    "/repository/" in f"/{p.lower()}" or "/repositories/" in f"/{p.lower()}"
                    or p.lower().endswith("repository.java")
                )
            ]
            if not be_supported:
                _record(req_label, tok, "backend.crud", ctrl_files + svc_files, "NOT_VERIFIABLE",
                        f"Static CRUD inspection not implemented for backend '{backend_kind}'.")
            elif not ctrl_files:
                _record(req_label, tok, "backend.crud.controller", svc_files + repo_files, "FAIL",
                        f"No backend controller/router file found for module '{mod.label}'.")
            else:
                ctrl_text = "\n".join(be_files[p] for p in ctrl_files)
                svc_text = "\n".join(be_files[p] for p in svc_files)
                if backend_kind == "spring-boot":
                    ctrl_methods = _extract_java_methods(ctrl_text)
                    svc_methods = _extract_java_methods(svc_text)
                    op_ann_map = {
                        "create": r"@PostMapping\b",
                        "read": r"@GetMapping\b",
                        "update": r"@(?:Put|Patch)Mapping\b",
                        "delete": r"@DeleteMapping\b",
                    }
                    for op in req_ops:
                        matching_m = [m for m in ctrl_methods if re.search(op_ann_map[op], m["annotations"])]
                        if not matching_m:
                            _record(req_label, tok, f"backend.crud.{op}", ctrl_files, "FAIL",
                                    f"Missing {op.upper()} endpoint annotation ({op_ann_map[op]}) in {', '.join(ctrl_files)}.")
                            continue
                        stub_reason = next((_is_stub_body(m["body"], "java") for m in matching_m if _is_stub_body(m["body"], "java")), None)
                        if stub_reason:
                            _record(req_label, tok, f"backend.crud.{op}", ctrl_files, "FAIL",
                                    f"Controller {op} handler is a {stub_reason} in {', '.join(ctrl_files)}.")
                            continue
                        # Verify controller invokes a declared, non-fake service/repository
                        wired = any(
                            _java_method_calls_wired_collaborator(m["body"], ctrl_text)
                            for m in matching_m
                        )
                        if not wired:
                            _record(req_label, tok, f"backend.crud.{op}", ctrl_files, "FAIL",
                                    f"Controller {op} handler does not call any service or repository method in {', '.join(ctrl_files)}.")
                            continue
                        # Check service update() for return-null stub (HMS PatientService defect!)
                        if op == "update" and svc_files:
                            upd_m = [m for m in svc_methods if "update" in m["name"].lower()]
                            if not upd_m:
                                _record(req_label, tok, "backend.crud.update.service", svc_files, "FAIL",
                                        f"No update() method found in {', '.join(svc_files)}.")
                                continue
                            bad_upd = next(
                                (m for m in upd_m if re.search(r"\breturn\s+null\s*;", m["body"])),
                                None,
                            )
                            if bad_upd:
                                _record(req_label, tok, "backend.crud.update.service", svc_files, "FAIL",
                                        f"Service method '{bad_upd['name']}()' in {', '.join(svc_files)} returns null when record is missing (breaks 404 handling).")
                                continue
                        _record(req_label, tok, f"backend.crud.{op}", ctrl_files + svc_files, "PASS",
                                f"Verified {op} endpoint and wiring in {', '.join(ctrl_files)}.")
                    # Cross-file service -> repository check
                    if svc_files and repo_files:
                        repo_wired = bool(re.search(r"\b(?:repository|repo|\w+Repo|\w+Repository)\.\w+\s*\(", svc_text, re.IGNORECASE))
                        if not repo_wired:
                            _record(req_label, tok, "wiring.service_repository", svc_files + repo_files, "FAIL",
                                    f"Service {', '.join(svc_files)} never calls repository {', '.join(repo_files)}.")
                        else:
                            _record(req_label, tok, "wiring.service_repository", svc_files + repo_files, "PASS",
                                    f"Service delegates to repository for '{mod.label}'.")
                elif backend_kind in ("fastapi", "flask"):
                    op_py_map = {
                        "create": r"@\w+\.post\s*\(",
                        "read": r"@\w+\.get\s*\(",
                        "update": r"@\w+\.(?:put|patch)\s*\(",
                        "delete": r"@\w+\.delete\s*\(",
                    }
                    for op in req_ops:
                        if not re.search(op_py_map[op], ctrl_text, re.IGNORECASE):
                            _record(req_label, tok, f"backend.crud.{op}", ctrl_files, "FAIL",
                                    f"Missing {op.upper()} route in {', '.join(ctrl_files)}.")
                        else:
                            _record(req_label, tok, f"backend.crud.{op}", ctrl_files, "PASS",
                                    f"Found {op.upper()} route in {', '.join(ctrl_files)}.")
                elif backend_kind == "express":
                    op_js_map = {
                        "create": r"\.(?:post)\s*\(",
                        "read": r"\.(?:get)\s*\(",
                        "update": r"\.(?:put|patch)\s*\(",
                        "delete": r"\.(?:delete)\s*\(",
                    }
                    for op in req_ops:
                        if not re.search(op_js_map[op], ctrl_text, re.IGNORECASE):
                            _record(req_label, tok, f"backend.crud.{op}", ctrl_files, "FAIL",
                                    f"Missing {op.upper()} route in {', '.join(ctrl_files)}.")
                        else:
                            _record(req_label, tok, f"backend.crud.{op}", ctrl_files, "PASS",
                                    f"Found {op.upper()} route in {', '.join(ctrl_files)}.")

        # --- Frontend CRUD ---
        if has_frontend:
            page_files = [
                p for p in fe_files
                if tok in p.lower() and (
                    "/pages/" in f"/{p.lower()}" or "/components/" in f"/{p.lower()}" or "/views/" in f"/{p.lower()}"
                )
            ]
            if not page_files:
                _record(req_label, tok, "frontend.crud.page", [], "FAIL",
                        f"No frontend page/component file found for module '{mod.label}'.")
            else:
                pg_text = "\n".join(fe_files[p] for p in page_files)
                for op in req_ops:
                    if op == "read":
                        ok = bool(re.search(r"\.getAll\s*\(|\.get\s*\(|fetch\s*\(|\.map\s*\(", pg_text))
                        _record(req_label, tok, "frontend.crud.read", page_files,
                                "PASS" if ok else "FAIL",
                                "Read/list rendering detected." if ok else f"No read/list API call or list rendering found in {', '.join(page_files)}.")
                    elif op == "create":
                        has_form = bool(re.search(r"<form\b|\bonSubmit\s*=", pg_text))
                        create_call_text = pg_text
                        # F6: Follow direct relative imports (depth=1) of local *Form components
                        if not has_form:
                            fe_file_set = set(fe_files.keys())
                            for pf in page_files:
                                pf_src = fe_files.get(pf) or ""
                                for spec in re.findall(
                                    r"""import\s+[^;]*?\bfrom\s+["'](\.[^"']+)["']""",
                                    pf_src,
                                ):
                                    if "form" not in spec.lower():
                                        continue
                                    cand = resolve_relative_js_module(
                                        pf,
                                        spec,
                                        fe_file_set,
                                        extensions=(".jsx", ".tsx", ".js", ".ts"),
                                        index_extensions=(".jsx", ".tsx"),
                                    )
                                    if cand and cand in fe_files:
                                        child_src = fe_files[cand]
                                        if re.search(r"<form\b|\bonSubmit\s*=", child_src):
                                            has_form = True
                                            create_call_text = create_call_text + "\n" + child_src
                                            break
                                if has_form:
                                    break
                        has_call = bool(re.search(r"\.create\s*\(|\.post\s*\(|\bcreate[A-Z]\w*\s*\(", create_call_text))
                        ok = has_form and has_call
                        _record(req_label, tok, "frontend.crud.create", page_files,
                                "PASS" if ok else "FAIL",
                                "Create form and API submission handler detected." if ok else (
                                    f"Missing create form (<form/onSubmit>) or API create call in {', '.join(page_files)} (read-only page does not satisfy CRUD)."
                                ))
                    elif op == "update":
                        has_call = bool(re.search(r"\.update\s*\(|\.put\s*\(|\.patch\s*\(|\bupdate[A-Z]\w*\s*\(", pg_text))
                        has_edit = bool(
                            re.search(
                                r"\b(?:edit|editing\w*|handleEdit\w*|handleUpdate\w*|update[A-Z]\w*)\b",
                                pg_text,
                                re.IGNORECASE,
                            )
                        ) or (
                            has_call and bool(re.search(r"\bhandleSave\b", pg_text))
                        )
                        ok = has_edit and has_call
                        _record(req_label, tok, "frontend.crud.update", page_files,
                                "PASS" if ok else "FAIL",
                                "Edit/update UI and API call detected." if ok else (
                                    f"Missing edit/update form or .update()/.put() API call in {', '.join(page_files)}."
                                ))
                    elif op == "delete":
                        has_call = bool(re.search(r"\.delete\s*\(|\bdelete[A-Z]\w*\s*\(|\bremove[A-Z]\w*\s*\(", pg_text))
                        _record(req_label, tok, "frontend.crud.delete", page_files,
                                "PASS" if has_call else "FAIL",
                                "Delete handler and API call detected." if has_call else (
                                    f"Missing delete action/API call in {', '.join(page_files)}."
                                ))
                # Loading / error / empty states check on CRUD pages
                missing_states = []
                if not re.search(r"\b(?:loading|isLoading|setLoading)\b", pg_text, re.IGNORECASE):
                    missing_states.append("loading")
                if not re.search(r"\b(?:catch|setError|error)\b", pg_text, re.IGNORECASE):
                    missing_states.append("error")
                if not re.search(r"(?:length\s*===?\s*0|!\w+\.length|no\s+\w+\s+(?:found|yet|available)|empty)", pg_text, re.IGNORECASE):
                    missing_states.append("empty")
                if missing_states:
                    _record(req_label, tok, "frontend.crud.states", page_files, "FAIL",
                            f"Missing UI state handling ({', '.join(missing_states)}) in {', '.join(page_files)}.")
                else:
                    _record(req_label, tok, "frontend.crud.states", page_files, "PASS",
                            "Loading, error, and empty states detected.")

    # 2. Authentication functional & security validation
    auth_caps = list(eff_reqs.auth_capabilities or [])
    fake_token_files = sorted(p for p, c in fe_files.items() if _FAKE_TOKEN_RE.search(c))
    if fake_token_files and (auth_caps or any("auth" in p.lower() or "login" in p.lower() for p in fe_files)):
        _record("Authentication security", "auth", "auth.no_fake_token", fake_token_files, "FAIL",
                f"Hardcoded fake/dummy token detected in {', '.join(fake_token_files)}.")

    if auth_caps:
        auth_be_files = [p for p in be_files if any(k in p.lower() for k in ("auth", "security", "user"))]
        auth_be_text = "\n".join(be_files[p] for p in auth_be_files)
        auth_ctx_candidates = [
            p for p, c in fe_files.items()
            if any(k in p.lower() for k in ("authcontext", "appcontext", "context/", "contexts/"))
            or "createContext(" in c
        ]
        login_fe_files = [p for p in fe_files if any(k in p.lower() for k in ("login", "signin", "authcontext"))]
        login_fe_text = "\n".join(fe_files[p] for p in dict.fromkeys(login_fe_files + auth_ctx_candidates))
        reg_fe_files = [p for p in fe_files if any(k in p.lower() for k in ("register", "signup"))]
        reg_fe_text = "\n".join(fe_files[p] for p in dict.fromkeys(reg_fe_files + auth_ctx_candidates))

        if "auth.login" in auth_caps:
            if has_backend:
                has_be_login = bool(re.search(r'["\']/(?:api/auth/)?login["\']|["\']/login["\']', auth_be_text))
                _record("auth.login", "auth", "auth.login.backend", auth_be_files,
                        "PASS" if has_be_login else "FAIL",
                        "Backend login endpoint present." if has_be_login else "Missing backend /login endpoint.")
            if has_frontend:
                calls_login_api = bool(re.search(r"authService\.login\s*\(|/auth/login", login_fe_text))
                _record("auth.login", "auth", "auth.login.frontend", login_fe_files,
                        "PASS" if calls_login_api else "FAIL",
                        "Frontend login calls backend login API." if calls_login_api else (
                            f"Frontend login does not call authService.login or /auth/login in {', '.join(login_fe_files) or 'frontend'}."
                        ))

        if "auth.register" in auth_caps:
            if has_backend:
                has_be_reg = bool(re.search(r'["\']/(?:api/auth/)?(?:register|signup)["\']|["\']/(?:register|signup)["\']', auth_be_text))
                _record("auth.register", "auth", "auth.register.backend", auth_be_files,
                        "PASS" if has_be_reg else "FAIL",
                        "Backend registration endpoint present." if has_be_reg else "Missing backend /register endpoint.")
            if has_frontend:
                reg_candidates = reg_fe_files or [p for p in login_fe_files if re.search(r"\bregister|signup\b", fe_files[p], re.IGNORECASE)]
                reg_text = "\n".join(fe_files[p] for p in dict.fromkeys(reg_candidates + auth_ctx_candidates))
                has_fe_reg = bool(reg_candidates and re.search(r"authService\.register\s*\(|/auth/register|/auth/signup", reg_text))
                _record("auth.register", "auth", "auth.register.frontend", reg_candidates,
                        "PASS" if has_fe_reg else "FAIL",
                        "Frontend registration UI calls backend register API." if has_fe_reg else (
                            "Missing frontend registration page/form calling /auth/register."
                        ))

        if "auth.password_hashing" in auth_caps and has_backend:
            plaintext_files = [p for p in auth_be_files if _PLAINTEXT_PW_EQ_RE.search(be_files[p])]
            has_encoder = bool(_PW_ENCODER_RE.search(auth_be_text))
            if plaintext_files:
                _record("auth.password_hashing", "auth", "auth.password_hashing", plaintext_files, "FAIL",
                        f"Plaintext password comparison detected in {', '.join(plaintext_files)}.")
            elif not has_encoder:
                _record("auth.password_hashing", "auth", "auth.password_hashing", auth_be_files, "FAIL",
                        "No password encoder/hashing library (e.g. BCryptPasswordEncoder, bcrypt, argon2) detected.")
            else:
                _record("auth.password_hashing", "auth", "auth.password_hashing", auth_be_files, "PASS",
                        "Password hashing encoder detected and no plaintext comparison found.")

            # Password exposure check on User entity / AuthController
            user_models = [p for p in auth_be_files if ("/model/" in f"/{p.lower()}" or "/entity/" in f"/{p.lower()}") and "user" in Path(p).stem.lower()]
            auth_ctrls = [p for p in auth_be_files if "authcontroller" in p.lower()]
            if user_models and auth_ctrls:
                user_txt = "\n".join(be_files[p] for p in user_models)
                ctrl_txt = "\n".join(be_files[p] for p in auth_ctrls)
                returns_raw_user = bool(re.search(r"ResponseEntity\.ok\(\s*user\.get\(\)\s*\)|return\s+user\.get\(\)", ctrl_txt))
                has_json_ignore = bool(re.search(r"@JsonIgnore[\s\S]{0,60}\bpassword\b", user_txt))
                if returns_raw_user and not has_json_ignore:
                    _record("auth.password_hashing", "auth", "auth.no_password_exposure", user_models + auth_ctrls, "FAIL",
                            f"AuthController returns raw User entity without @JsonIgnore on password in {', '.join(user_models + auth_ctrls)}.")
                else:
                    _record("auth.password_hashing", "auth", "auth.no_password_exposure", user_models + auth_ctrls, "PASS",
                            "Password field is not exposed directly in auth response.")

        if "auth.protected_routes" in auth_caps:
            if has_backend:
                has_be_sec = bool(re.search(
                    r"\b(?:SecurityFilterChain|EnableWebSecurity|OncePerRequestFilter|JwtAuthenticationFilter|Depends\s*\(\s*get_current\w*|OAuth2PasswordBearer|HTTPBearer|authenticateToken|requireAuth|jwt\.verify)\b",
                    "\n".join(be_files.values()),
                ))
                _record("auth.protected_routes", "auth", "auth.protected_routes.backend", auth_be_files,
                        "PASS" if has_be_sec else "FAIL",
                        "Backend route authentication guard detected." if has_be_sec else "No backend authentication filter/middleware/SecurityFilterChain detected.")
            if has_frontend:
                guard_files = [p for p, c in fe_files.items() if re.search(r"\b(?:ProtectedRoute|PrivateRoute|RequireAuth)\b", c)]
                guard_ok = any(
                    re.search(r"\b(?:user|token|isAuthenticated)\b", fe_files[p]) and re.search(r"Navigate|redirect|/login", fe_files[p])
                    for p in guard_files
                )
                _record("auth.protected_routes", "auth", "auth.protected_routes.frontend", guard_files,
                        "PASS" if guard_ok else "FAIL",
                        "Frontend protected route guard uses auth state." if guard_ok else "Missing ProtectedRoute/PrivateRoute guard checking auth state and redirecting to /login.")

    # 3. Cross-file API client export usage & HTTP method+path alignment
    api_exports = _extract_js_api_exports(fe_files)
    if api_exports:
        unused_symbols: list[str] = []
        unused_files: set[str] = set()
        be_routes = _collect_backend_routes_with_methods(be_files) if has_backend else set()
        verb_mismatches: list[str] = []
        for ex in api_exports:
            sym = ex["symbol"]
            obj = ex["object"]
            meth = ex["method_name"]
            if obj:
                used = bool(re.search(rf"\b{re.escape(obj)}\.{re.escape(meth)}\s*\(", non_api_fe_text))
            else:
                used = bool(re.search(rf"\b{re.escape(meth)}\s*\(", non_api_fe_text))
            if not used:
                unused_symbols.append(sym)
                unused_files.add(ex["file"])
            if be_routes and ex["path"].startswith("/api"):
                if not any(v == ex["http_method"] and (r == ex["path"] or r.split("/{id}", 1)[0] == ex["path"].split("/{id}", 1)[0]) for v, r in be_routes):
                    verb_mismatches.append(f"{sym} ({ex['http_method']} {ex['path']})")
                    unused_files.add(ex["file"])
        if unused_symbols:
            _record("API wiring", "wiring", "wiring.api_exports_used", sorted(unused_files), "FAIL",
                    f"Unused exported API method(s): {', '.join(unused_symbols[:10])}.")
        else:
            _record("API wiring", "wiring", "wiring.api_exports_used", sorted({e['file'] for e in api_exports}), "PASS",
                    f"All {len(api_exports)} exported API method(s) are used by frontend code.")
        if be_routes:
            if verb_mismatches:
                _record("API wiring", "wiring", "wiring.api_method_path_match", sorted(unused_files), "FAIL",
                        f"API method/path mismatch against backend: {', '.join(verb_mismatches[:8])}.")
            else:
                _record("API wiring", "wiring", "wiring.api_method_path_match", sorted({e['file'] for e in api_exports}), "PASS",
                        "All frontend API HTTP methods and paths match backend routes.")

    failed_results = [r for r in results if r["status"] == "FAIL"]
    not_verifiable_results = [r for r in results if r["status"] == "NOT_VERIFIABLE"]
    pass_count = sum(1 for r in results if r["status"] == "PASS")
    issues = [
        f"[{r['module']}:{r['capability']}] ({r['status']}) {r['reason']}"
        for r in failed_results + not_verifiable_results
    ]
    return {
        "valid": not failed_results and not not_verifiable_results,
        "results": results,
        "failed_results": failed_results,
        "not_verifiable_results": not_verifiable_results,
        "affected_files": sorted(affected_files),
        "issues": issues,
        "summary": {
            "pass": pass_count,
            "fail": len(failed_results),
            "not_verifiable": len(not_verifiable_results),
        },
    }


def validate_generated_modules(
    files: dict[str, str],
    goal: str,
    stack: dict[str, Any],
    *,
    requirements: Optional[ProjectRequirements] = None,
) -> dict[str, Any]:
    """Validates actual generated files against extracted user requirements.

    Combines vertical-slice/orphan-model checks with source-code-level functional
    requirement validation (P0-3) so filename presence alone never passes.
    """
    eff_stack = stack or detect_project_stack(goal)
    eff_reqs = requirements if requirements is not None else (extract_structured_requirements(goal, eff_stack) if goal else ProjectRequirements())
    req_modules = [{"label": m.label, "token": m.token} for m in eff_reqs.modules] if goal else []
    non_empty_paths = [
        _norm_bp_path(p) for p, content in (files or {}).items()
        if (content or "").strip() and not str(p).lower().endswith("verification_report.md")
    ]
    if not non_empty_paths:
        return {
            "valid": False,
            "requested_modules": req_modules,
            "missing_modules": [m["label"] for m in req_modules],
            "incomplete_slices": [],
            "orphan_models": [],
            "missing_categories": ["empty_project"],
            "issues": ["No non-empty generated files exist to verify against requirements."],
            "functional_validation": None,
            "functional_results": [],
            "affected_files": [],
        }

    # Only run full domain-module validation when explicit requirements are present
    # or when a Spring Boot backend defines domain models that must not be orphaned.
    backend = str((eff_stack or {}).get("backend") or "").lower()
    has_java_models = backend == "spring-boot" and any(
        ("/model/" in f"/{p.lower()}" or "/entity/" in f"/{p.lower()}") and p.lower().endswith(".java")
        for p in non_empty_paths
    )
    has_explicit_mods = any(m.source == "explicit" for m in eff_reqs.modules)
    should_run_func = bool(
        has_explicit_mods
        or eff_reqs.auth_capabilities
        or len(req_modules) >= 2
        or has_java_models
    )
    if not should_run_func:
        return {
            "valid": True,
            "requested_modules": req_modules,
            "missing_modules": [],
            "incomplete_slices": [],
            "orphan_models": [],
            "missing_categories": [],
            "issues": [],
            "functional_validation": None,
            "functional_results": [],
            "affected_files": [],
        }

    synthetic_bp = {
        "required_files": [{"path": p, "layer": infer_layer_for_path(p)} for p in non_empty_paths],
        "entry_points": {},
    }
    full_val = validate_blueprint_for_stack(synthetic_bp, eff_stack, goal=goal, requirements=eff_reqs)
    req_cats = {"missing_modules", "incomplete_slices", "orphan_models", "missing_dependencies"}
    filtered_cats = [c for c in (full_val.get("missing_categories") or []) if c in req_cats]
    req_issues = [
        iss for iss in (full_val.get("issues") or [])
        if any(
            kw in iss.lower()
            for kw in (
                "missing module",
                "incomplete backend",
                "orphan model",
                "userrepository",
                "authcontroller",
                "missing frontend dashboard",
            )
        )
    ]

    # Run P0-3 functional capability validation on actual source code
    func_val = validate_functional_requirements(files, goal, eff_stack, requirements=eff_reqs)
    if not func_val["valid"]:
        if "functional_requirements" not in filtered_cats:
            filtered_cats.append("functional_requirements")
        req_issues.extend(func_val["issues"])

    return {
        "valid": not req_issues and func_val["valid"],
        "requested_modules": req_modules,
        "missing_modules": list(full_val.get("missing_modules") or []),
        "incomplete_slices": list(full_val.get("incomplete_slices") or []),
        "orphan_models": list(full_val.get("orphan_models") or []),
        "missing_categories": filtered_cats,
        "issues": req_issues,
        "functional_validation": func_val,
        "functional_results": list(func_val.get("results") or []),
        "affected_files": list(func_val.get("affected_files") or []),
    }


def enrich_blueprint_with_missing(
    blueprint: dict[str, Any],
    validation: dict[str, Any],
) -> dict[str, Any]:
    """Merges deterministic missing required files and entry points without duplicating entries."""
    bp = dict(blueprint or {})
    merged_files: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    for item in bp.get("required_files") or []:
        if not isinstance(item, dict) or not item.get("path"):
            continue
        p = _norm_bp_path(item["path"])
        if p in seen_paths:
            continue
        seen_paths.add(p)
        merged_files.append({
            "path": p,
            "layer": item.get("layer") or infer_layer_for_path(p),
            "purpose": str(item.get("purpose") or "")[:180],
        })

    for item in (validation or {}).get("missing_files") or []:
        p = _norm_bp_path(item.get("path") or "")
        if not p or p in seen_paths:
            continue
        seen_paths.add(p)
        merged_files.append({
            "path": p,
            "layer": item.get("layer") or infer_layer_for_path(p),
            "purpose": str(item.get("purpose") or "")[:180],
        })

    entry_points = {
        str(k): _norm_bp_path(str(v))
        for k, v in (bp.get("entry_points") or {}).items()
        if isinstance(v, str) and v.strip()
    }
    for k, v in ((validation or {}).get("missing_entry_points") or {}).items():
        nv = _norm_bp_path(str(v))
        if nv and not entry_points.get(k):
            entry_points[str(k)] = nv
        if nv and nv not in seen_paths:
            seen_paths.add(nv)
            merged_files.append({
                "path": nv,
                "layer": infer_layer_for_path(nv),
                "purpose": f"Required {k} entry point",
            })

    folders: list[str] = []
    seen_folders: set[str] = set()
    for f in bp.get("folders") or []:
        nf = _norm_bp_path(str(f)).rstrip("/")
        if nf and nf not in seen_folders:
            seen_folders.add(nf)
            folders.append(nf)
    for item in merged_files:
        parent = str(Path(item["path"]).parent).replace("\\", "/")
        if parent not in ("", ".") and parent not in seen_folders:
            seen_folders.add(parent)
            folders.append(parent)

    return {
        "folders": folders,
        "required_files": merged_files,
        "dependencies": bp.get("dependencies") or {"python": [], "node": []},
        "entry_points": entry_points,
        "api_endpoints": list(bp.get("api_endpoints") or []),
        "contracts": list(bp.get("contracts") or []),
        "raw_plan": str(bp.get("raw_plan") or ""),
    }


def build_blueprint_correction_prompt(
    goal: str,
    stack: dict[str, Any],
    blueprint: dict[str, Any],
    validation: dict[str, Any],
    *,
    requirements: Optional[ProjectRequirements] = None,
) -> str:
    """Builds a targeted planner correction prompt for an incomplete blueprint."""
    existing_paths = [_norm_bp_path(f["path"]) for f in (blueprint.get("required_files") or []) if isinstance(f, dict) and f.get("path")]
    missing_issues = list((validation or {}).get("issues") or [])
    rec_cats = list((validation or {}).get("recommended_categories") or [])
    missing_files = [_norm_bp_path(m["path"]) for m in ((validation or {}).get("missing_files") or []) if m.get("path")]

    lines = [
        f"BLUEPRINT CORRECTION REQUIRED for: {goal}",
        "",
        f"{_stack_summary(stack)}",
    ]
    if requirements is not None and requirements.valid:
        lines.extend(["", requirements.format_for_prompt()])
    lines.extend([
        "",
        "Your previous === BLUEPRINT_JSON === was incomplete. Preserve all valid existing entries and return a COMPLETE corrected === BLUEPRINT_JSON === block.",
        "",
        "Existing valid required_files (keep these):",
        *(f"- {p}" for p in existing_paths[:40]),
        "",
        "Blocking missing items to add:",
        *(f"- {iss}" for iss in missing_issues),
    ])
    if missing_files:
        lines.extend(["", "Suggested missing paths to include:", *(f"- {p}" for p in missing_files)])
    orphan_models = list((validation or {}).get("orphan_models") or [])
    if orphan_models:
        lines.extend([
            "",
            "Orphan models detected (add matching Repository, Service, Controller, AND frontend page/component for EACH, or remove if unused):",
            *(f"- {p}" for p in orphan_models),
        ])
    incomplete_slices = list((validation or {}).get("incomplete_slices") or [])
    if incomplete_slices:
        lines.extend([
            "",
            "Incomplete vertical slices to complete:",
            *(f"- {s}" for s in incomplete_slices),
        ])
    missing_modules = list((validation or {}).get("missing_modules") or [])
    if missing_modules:
        if stack.get("has_backend") and stack.get("has_frontend"):
            mod_scope = "full backend + frontend files"
        elif stack.get("has_frontend"):
            mod_scope = "frontend files"
        else:
            mod_scope = "backend files"
        lines.extend([
            "",
            f"Missing requested modules (add {mod_scope} for EACH):",
            *(f"- {m}" for m in missing_modules),
        ])
    missing_pages = list((validation or {}).get("missing_pages") or [])
    if missing_pages:
        lines.extend([
            "",
            "Missing requested frontend pages (add dedicated page/component for EACH):",
            *(f"- {p}" for p in missing_pages),
        ])
    missing_auth = list((validation or {}).get("missing_auth_capabilities") or [])
    if missing_auth:
        lines.extend([
            "",
            "Missing authentication capabilities (implement EACH separately):",
            *(f"- {a}" for a in missing_auth),
        ])
    if rec_cats:
        lines.extend([
            "",
            "Also enumerate files for these missing architectural categories if applicable:",
            *(f"- {c}" for c in rec_cats),
        ])
    lines.extend([
        "",
        "Ensure:",
        "- EVERY file referenced by imports or routers is explicitly listed in required_files (no omissions).\n"
        "- Include the exact manifests, entry points, modules, styling/config, and README.md for the DETECTED stack only — do NOT introduce Python/FastAPI files unless Python/FastAPI was requested.\n"
        "- entry_points contains valid non-empty backend and/or frontend paths that exist in required_files.",
        "",
        "Return ONLY the corrected prose summary followed by:\n=== BLUEPRINT_JSON ===\n```json\n{...}\n```",
    ])
    return "\n".join(lines)


def _stack_uses_tailwind(
    stack: dict[str, Any],
    goal: str = "",
    requirements: Optional[ProjectRequirements] = None,
) -> bool:
    """Determines whether Tailwind CSS is selected for this project (never forces Tailwind on plain CSS)."""
    if requirements is not None and any("tailwind" in u.lower() for u in (requirements.ui_requirements or [])):
        return True
    if goal and re.search(r"\btailwind\b", goal, re.IGNORECASE):
        return True
    return bool(stack.get("use_tailwind"))


def _stack_requests_auth(
    stack: dict[str, Any],
    *,
    goal: str = "",
    requirements: Optional[ProjectRequirements] = None,
) -> bool:
    """Determines whether authentication dependencies/files should be included."""
    if requirements is not None:
        return bool(requirements.auth_capabilities)
    if "include_auth" in stack and stack.get("include_auth") is not None:
        return bool(stack.get("include_auth"))
    if goal:
        return bool(
            re.search(
                r"\b(?:auth(?:entication|orization)?|login|log\s+in|sign\s+in|signup|sign\s+up|"
                r"register|registration|jwt|oauth|rbac|password)\b",
                goal,
                re.IGNORECASE,
            )
        )
    return False


def _backend_db_driver_info(backend: str, databases: list[str]) -> dict[str, Any]:
    """Single source of truth for stack-appropriate DB drivers and env-based connection config."""
    be = str(backend or "").lower()
    norm_dbs = [str(d or "").strip().lower() for d in (databases or []) if str(d or "").strip()]
    db_key = ""
    for cand in norm_dbs:
        if "mysql" in cand or "mariadb" in cand:
            db_key = "mysql"
            break
        if "postgres" in cand:
            db_key = "postgresql"
            break
        if "sqlite" in cand:
            db_key = "sqlite"
            break
        if "mongo" in cand:
            db_key = "mongodb"
            break
        if "redis" in cand:
            db_key = "redis"
    db_label = ", ".join(norm_dbs) if norm_dbs else (db_key or "configured database")

    py_drivers: list[str] = []
    node_drivers: list[str] = []
    java_drivers: list[str] = []
    env_vars: list[str] = []
    env_rule = ""

    if be == "fastapi":
        if db_key == "mysql":
            py_drivers = ["pymysql"]
            env_vars = ["DATABASE_URL=mysql+pymysql://${DB_USER}:${DB_PASSWORD}@${DB_HOST}:3306/${DB_NAME}"]
            env_rule = "Configure `DATABASE_URL` via env var (e.g. `mysql+pymysql://...` using `DB_HOST`, never hardcode credentials or `localhost` in production)."
        elif db_key == "postgresql":
            py_drivers = ["psycopg2-binary"]
            env_vars = ["DATABASE_URL=postgresql://${DB_USER}:${DB_PASSWORD}@${DB_HOST}:5432/${DB_NAME}"]
            env_rule = "Configure `DATABASE_URL` via env var (e.g. `postgresql://...` using `DB_HOST`, never hardcode credentials)."
        elif db_key == "mongodb":
            py_drivers = ["motor"]
            env_vars = ["MONGODB_URL=mongodb://${DB_HOST}:27017/${DB_NAME}"]
            env_rule = "Configure `MONGODB_URL` via env var (never hardcode credentials)."
        else:
            env_vars = ["DATABASE_URL=sqlite:///./app.db"]
            env_rule = "Configure `DATABASE_URL` via env var (default `sqlite:///./app.db` for standalone SQLite)."
    elif be == "express":
        if db_key == "mysql":
            node_drivers = ["mysql2"]
            env_vars = ["DB_HOST=db", "DB_PORT=3306", "DB_USER=app_user", "DB_PASSWORD=change_me", "DB_NAME=app_db"]
            env_rule = "Use `mysql2` pool configured from env vars (`DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME` or `DATABASE_URL`); never hardcode credentials or `localhost`."
        elif db_key == "postgresql":
            node_drivers = ["pg"]
            env_vars = ["DATABASE_URL=postgresql://app_user:change_me@db:5432/app_db", "DB_HOST=db", "DB_PORT=5432"]
            env_rule = "Use `pg` Pool configured from `DATABASE_URL` / `DB_*` env vars; never hardcode credentials or `localhost`."
        elif db_key == "mongodb":
            node_drivers = ["mongoose"]
            env_vars = ["MONGODB_URI=mongodb://db:27017/app_db"]
            env_rule = "Use `mongoose` connected via `MONGODB_URI` env var; never hardcode credentials."
        elif db_key == "sqlite":
            node_drivers = ["better-sqlite3"]
            env_vars = ["DATABASE_PATH=./data/app.db"]
            env_rule = "Use `better-sqlite3` configured via `DATABASE_PATH` env var (default `./data/app.db`)."
        else:
            env_vars = ["DATABASE_URL="]
            env_rule = "Configure the database connection strictly via environment variables in `backend/.env.example`."
    elif be == "spring-boot":
        if db_key == "sqlite":
            java_drivers = ["org.xerial:sqlite-jdbc", "org.hibernate.orm:hibernate-community-dialects"]
            env_vars = ["SPRING_DATASOURCE_URL=jdbc:sqlite:app.db"]
            env_rule = (
                "Include `org.xerial:sqlite-jdbc` and `org.hibernate.orm:hibernate-community-dialects`, and configure "
                "`spring.datasource.url=${SPRING_DATASOURCE_URL:jdbc:sqlite:app.db}`, "
                "`spring.datasource.driver-class-name=org.sqlite.JDBC`, and "
                "`spring.jpa.database-platform=org.hibernate.community.dialect.SQLiteDialect`."
            )
        elif db_key == "mysql":
            java_drivers = ["com.mysql:mysql-connector-j"]
            env_vars = ["SPRING_DATASOURCE_URL=jdbc:mysql://db:3306/app_db", "SPRING_DATASOURCE_USERNAME=app_user", "SPRING_DATASOURCE_PASSWORD=change_me"]
            env_rule = (
                "Include `com.mysql:mysql-connector-j` and configure env-overridable "
                "`${SPRING_DATASOURCE_URL:...}`, `${SPRING_DATASOURCE_USERNAME:...}`, `${SPRING_DATASOURCE_PASSWORD:...}`."
            )
        elif db_key == "postgresql":
            java_drivers = ["org.postgresql:postgresql"]
            env_vars = ["SPRING_DATASOURCE_URL=jdbc:postgresql://db:5432/app_db", "SPRING_DATASOURCE_USERNAME=app_user", "SPRING_DATASOURCE_PASSWORD=change_me"]
            env_rule = (
                "Include `org.postgresql:postgresql` and configure env-overridable "
                "`${SPRING_DATASOURCE_URL:...}`, `${SPRING_DATASOURCE_USERNAME:...}`, `${SPRING_DATASOURCE_PASSWORD:...}`."
            )
        else:
            java_drivers = ["com.h2database:h2"]
            env_vars = ["SPRING_DATASOURCE_URL=jdbc:h2:mem:appdb"]
            env_rule = "Configure env-overridable `${SPRING_DATASOURCE_URL:...}` in `application.properties`."

    return {
        "db_key": db_key,
        "db_label": db_label,
        "python_drivers": py_drivers,
        "node_drivers": node_drivers,
        "java_drivers": java_drivers,
        "env_vars": env_vars,
        "env_rule": env_rule,
    }


def _build_blueprint_example_for_stack(
    stack: dict[str, Any],
    *,
    use_tailwind: Optional[bool] = None,
    include_auth: Optional[bool] = None,
    goal: str = "",
    requirements: Optional[ProjectRequirements] = None,
) -> tuple[dict[str, Any], str]:
    """Returns a stack-matched (example_blueprint, categories_note) without defaulting to Python."""
    be = str(stack.get("backend") or "").lower()
    fe = str(stack.get("frontend") or "").lower()
    is_fs = bool(stack.get("is_fullstack"))
    dbs = list(stack.get("databases") or [])
    db_info = _backend_db_driver_info(be, dbs)
    db_label = db_info["db_label"]
    tw = _stack_uses_tailwind(stack, goal=goal, requirements=requirements) if use_tailwind is None else bool(use_tailwind)
    want_auth = (
        bool(include_auth)
        if include_auth is not None
        else _stack_requests_auth(stack, goal=goal, requirements=requirements)
    )

    fe_react_files = [
        {"path": "frontend/package.json", "layer": "frontend_core", "purpose": "Node dependencies & Vite scripts"},
        {"path": "frontend/vite.config.js", "layer": "frontend_core", "purpose": "Vite dev/build configuration"},
        *(
            [
                {"path": "frontend/tailwind.config.js", "layer": "frontend_core", "purpose": "Tailwind CSS configuration"},
                {"path": "frontend/postcss.config.js", "layer": "frontend_core", "purpose": "PostCSS configuration for Tailwind"},
            ]
            if tw
            else []
        ),
        {"path": "frontend/index.html", "layer": "frontend_core", "purpose": "HTML entry page"},
        {"path": "frontend/src/main.jsx", "layer": "frontend_core", "purpose": "React root entry point (imports index.css & mounts single BrowserRouter)"},
        {"path": "frontend/src/services/api.js", "layer": "frontend_core", "purpose": "HTTP API client"},
        {"path": "frontend/src/contexts/AppContext.jsx", "layer": "frontend_core", "purpose": "Global state context"},
        {"path": "frontend/src/index.css", "layer": "frontend_ui", "purpose": "Global styling (Tailwind directives)" if tw else "Global plain CSS styling"},
        {"path": "frontend/src/components/Navbar.jsx", "layer": "frontend_ui", "purpose": "Reusable UI navigation component"},
        {"path": "frontend/src/pages/HomePage.jsx", "layer": "frontend_ui", "purpose": "Route page views"},
        {"path": "frontend/src/App.jsx", "layer": "frontend_ui", "purpose": "Root component, providers & routes"},
    ]
    fe_node_deps = [
        "react", "react-dom", "react-router-dom", "axios", "vite", "@vitejs/plugin-react",
        *(["tailwindcss", "postcss", "autoprefixer"] if tw else []),
    ]

    if is_fs and be == "fastapi":
        auth_files = (
            [
                {"path": "backend/app/services/auth_service.py", "layer": "backend_services", "purpose": "Password hashing & JWT auth"},
                {"path": "backend/app/routers/auth.py", "layer": "backend_entry", "purpose": "Auth API router (login/register)"},
            ]
            if want_auth
            else []
        )
        auth_py_deps = ["passlib[bcrypt]", "python-jose[cryptography]", "email-validator", "python-multipart"] if want_auth else []
        db_py_deps = [] if db_info["db_key"] == "mongodb" else ["sqlalchemy"]
        example_bp = {
            "folders": [
                "backend/app/models", "backend/app/schemas", "backend/app/services", "backend/app/routers", "backend/tests",
                "frontend/src/services", "frontend/src/contexts", "frontend/src/components", "frontend/src/pages",
            ],
            "required_files": [
                {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "Python dependencies"},
                {"path": "backend/.env.example", "layer": "backend_core", "purpose": f"Environment variable template ({db_label} config)"},
                {"path": "backend/app/config.py", "layer": "backend_core", "purpose": "Application settings (env-based DB config)"},
                {"path": "backend/app/database.py", "layer": "backend_core", "purpose": f"Database engine & session ({db_label} via DATABASE_URL)"},
                {"path": "backend/app/models/__init__.py", "layer": "backend_core", "purpose": "ORM models export"},
                {"path": "backend/app/models/entities.py", "layer": "backend_core", "purpose": "Database ORM entities"},
                {"path": "backend/app/schemas/schemas.py", "layer": "backend_core", "purpose": "Pydantic request/response schemas"},
                *auth_files,
                {"path": "backend/app/services/domain_service.py", "layer": "backend_services", "purpose": "Core business logic"},
                {"path": "backend/app/routers/health.py", "layer": "backend_entry", "purpose": "Health check endpoint (GET /api/health)"},
                {"path": "backend/app/routers/items.py", "layer": "backend_entry", "purpose": "Domain API routers"},
                {"path": "backend/app/main.py", "layer": "backend_entry", "purpose": "FastAPI app, CORS & router registration"},
                {"path": "backend/tests/test_api.py", "layer": "tests", "purpose": "Automated pytest API & health tests"},
                *fe_react_files,
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {
                "python": ["fastapi", "uvicorn", *db_py_deps, *db_info["python_drivers"], "pydantic-settings", *auth_py_deps, "pytest", "httpx"],
                "node": list(fe_node_deps),
            },
            "entry_points": {"backend": "backend/app/main.py", "frontend": "frontend/src/main.jsx"},
            "api_endpoints": [
                {"method": "GET", "path": "/api/health"},
                {"method": "GET", "path": "/api/..."},
            ],
            "contracts": ["Frontend API client paths match FastAPI router prefixes"],
        }
        auth_note = (
            "Include real password hashing & JWT auth (`auth_service.py`, `routers/auth.py`). "
            if want_auth
            else "Do NOT add unnecessary auth libraries (`passlib`, `python-jose`) unless authentication was requested. "
        )
        note = (
            "MANDATORY: Enumerate EVERY file to be generated inside required_files (do NOT list only 3-4 files). "
            "For React + FastAPI include: backend requirements.txt, FastAPI entry point (main.py), "
            f"env-based database config & initialization ({db_label}), models, schemas, services, health router (`GET /api/health`), "
            "ALL API routers, automated tests (`backend/tests/test_api.py`), "
            "frontend package.json, index.html, main.jsx, App.jsx, API client, contexts/state management, "
            "ALL components, ALL pages, styling/configuration (vite.config.js, index.css, .env.example), and README.md. "
            f"{auth_note}"
            f"{db_info['env_rule']} "
            "Every file imported by main.py or App.jsx MUST appear in required_files.\n"
            "entry_points MUST specify exact non-empty backend and frontend paths present in required_files.\n\n"
        )
        return example_bp, note

    if is_fs and be == "express":
        auth_files = (
            [{"path": "backend/src/middleware/auth.js", "layer": "backend_services", "purpose": "JWT auth middleware"}]
            if want_auth
            else []
        )
        auth_node_deps = ["bcryptjs", "jsonwebtoken"] if want_auth else []
        example_bp = {
            "folders": [
                "backend/src/config", "backend/src/models", "backend/src/controllers",
                "backend/src/routes", "backend/src/middleware", "backend/tests",
                "frontend/src/services", "frontend/src/contexts", "frontend/src/components", "frontend/src/pages",
            ],
            "required_files": [
                {"path": "backend/package.json", "layer": "backend_core", "purpose": f"Node.js & Express dependencies ({db_label})"},
                {"path": "backend/.env.example", "layer": "backend_core", "purpose": f"Environment variable template ({db_label} config)"},
                {"path": "backend/src/config/db.js", "layer": "backend_core", "purpose": f"Env-based database connection ({db_label})"},
                {"path": "backend/src/models/entities.js", "layer": "backend_core", "purpose": "Database models/schemas"},
                {"path": "backend/src/middleware/errorHandler.js", "layer": "backend_services", "purpose": "Centralized error handling middleware"},
                *auth_files,
                {"path": "backend/src/controllers/itemController.js", "layer": "backend_services", "purpose": "Request handlers"},
                {"path": "backend/src/routes/health.js", "layer": "backend_entry", "purpose": "Health check route (GET /api/health)"},
                {"path": "backend/src/routes/items.js", "layer": "backend_entry", "purpose": "Express API routes"},
                {"path": "backend/src/server.js", "layer": "backend_entry", "purpose": "Express app, CORS & route mounting"},
                {"path": "backend/tests/api.test.js", "layer": "tests", "purpose": "Automated API & health tests"},
                *fe_react_files,
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {
                "python": [],
                "node": ["express", "cors", "dotenv", *db_info["node_drivers"], *auth_node_deps, *fe_node_deps],
            },
            "entry_points": {"backend": "backend/src/server.js", "frontend": "frontend/src/main.jsx"},
            "api_endpoints": [
                {"method": "GET", "path": "/api/health"},
                {"method": "GET", "path": "/api/..."},
            ],
            "contracts": ["Frontend API client paths match Express route mounts"],
        }
        driver_note = (
            f"Include `{', '.join(db_info['node_drivers'])}` in `backend/package.json`. "
            if db_info["node_drivers"]
            else ""
        )
        auth_note = (
            "Include real password hashing & JWT middleware (`bcryptjs`, `jsonwebtoken`, `middleware/auth.js`). "
            if want_auth
            else "Do NOT add unnecessary auth dependencies (`bcryptjs`, `jsonwebtoken`) unless authentication was requested. "
        )
        note = (
            "MANDATORY: Use Node.js + Express ONLY for the backend (DO NOT generate any Python or FastAPI files). "
            f"{driver_note}{db_info['env_rule']} {auth_note}"
            "Enumerate backend/package.json, backend/.env.example, db config, models, error middleware, controllers, "
            "health route (`GET /api/health`), domain routes, server.js, automated test file (`backend/tests/api.test.js`), "
            "all React frontend files, and README.md.\n\n"
        )
        return example_bp, note

    if is_fs and be == "spring-boot":
        use_gradle = str(stack.get("build_tool") or "").lower() == "gradle"
        manifest_entry = (
            [
                {"path": "backend/build.gradle", "layer": "backend_core", "purpose": f"Gradle dependencies (Spring Boot 3, {db_label})"},
                {"path": "backend/settings.gradle", "layer": "backend_core", "purpose": "Gradle project settings"},
            ]
            if use_gradle
            else [
                {"path": "backend/pom.xml", "layer": "backend_core", "purpose": f"Maven dependencies (Spring Boot 3, {db_label})"},
            ]
        )
        build_note = (
            "Gradle (`backend/build.gradle` + `backend/settings.gradle`) ONLY — DO NOT generate `pom.xml`"
            if use_gradle
            else "Maven (`backend/pom.xml`)"
        )
        java_deps = [
            "org.springframework.boot:spring-boot-starter-web",
            "org.springframework.boot:spring-boot-starter-data-jpa",
            "org.springframework.boot:spring-boot-starter-validation",
            *db_info["java_drivers"],
            *(["org.springframework.boot:spring-boot-starter-security"] if want_auth else []),
            "org.springframework.boot:spring-boot-starter-test",
        ]
        auth_files = (
            [{"path": "backend/src/main/java/com/app/config/SecurityConfig.java", "layer": "backend_core", "purpose": "Spring Security & BCryptPasswordEncoder config"}]
            if want_auth
            else []
        )
        example_bp = {
            "folders": [
                "backend/src/main/java/com/app/config",
                "backend/src/main/java/com/app/model",
                "backend/src/main/java/com/app/repository",
                "backend/src/main/java/com/app/service",
                "backend/src/main/java/com/app/controller",
                "backend/src/main/resources",
                "backend/src/test/java/com/app/controller",
                "frontend/src/services", "frontend/src/contexts", "frontend/src/components", "frontend/src/pages",
            ],
            "required_files": [
                *manifest_entry,
                {"path": "backend/.env.example", "layer": "backend_core", "purpose": f"Environment variable template ({db_label} datasource)"},
                {"path": "backend/src/main/resources/application.properties", "layer": "backend_core", "purpose": f"Env-based Spring datasource config ({db_label})"},
                {"path": "backend/src/main/java/com/app/config/CorsConfig.java", "layer": "backend_core", "purpose": "CORS configuration"},
                {"path": "backend/src/main/java/com/app/config/GlobalExceptionHandler.java", "layer": "backend_core", "purpose": "Global @RestControllerAdvice exception & validation handler"},
                *auth_files,
                {"path": "backend/src/main/java/com/app/model/Entity.java", "layer": "backend_core", "purpose": "One JPA entity file per requested domain module"},
                {"path": "backend/src/main/java/com/app/repository/EntityRepository.java", "layer": "backend_core", "purpose": "One Spring Data repository per requested domain module"},
                {"path": "backend/src/main/java/com/app/service/DomainService.java", "layer": "backend_services", "purpose": "One service class per requested domain module"},
                {"path": "backend/src/main/java/com/app/controller/HealthController.java", "layer": "backend_entry", "purpose": "Health check endpoint (GET /api/health)"},
                {"path": "backend/src/main/java/com/app/controller/ApiController.java", "layer": "backend_entry", "purpose": "One REST controller per requested domain module"},
                {"path": "backend/src/main/java/com/app/Application.java", "layer": "backend_entry", "purpose": "Spring Boot main class"},
                {"path": "backend/src/test/java/com/app/controller/ApiControllerTest.java", "layer": "tests", "purpose": "Spring Boot controller & health tests"},
                *fe_react_files,
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {
                "python": [],
                "node": list(fe_node_deps),
                "java": java_deps,
            },
            "entry_points": {
                "backend": "backend/src/main/java/com/app/Application.java",
                "frontend": "frontend/src/main.jsx",
            },
            "api_endpoints": [
                {"method": "GET", "path": "/api/health"},
                {"method": "GET", "path": "/api/..."},
            ],
            "contracts": ["Frontend API client paths match Spring Boot @RestController mappings"],
        }
        note = (
            f"MANDATORY: Use Java + Spring Boot with {build_note} for the backend (DO NOT generate any Python or FastAPI files). "
            f"{db_info['env_rule']} "
            "Include `GlobalExceptionHandler.java` (`@RestControllerAdvice`), `HealthController.java` (`GET /api/health`), "
            "`backend/.env.example`, and controller tests under `backend/src/test/java/com/app/controller/`. "
            "Keep ALL backend files under `backend/` and ALL frontend files under `frontend/` (NEVER mix them in a single root `src/`). "
            "DO NOT emit only one placeholder `Entity.java` — enumerate a complete vertical slice "
            "(model, repository, service, REST controller, and frontend page/component) for EVERY domain module requested by the user.\n\n"
        )
        return example_bp, note

    if is_fs and be == "laravel":
        example_bp = {
            "folders": [
                "backend/app/Models", "backend/app/Http/Controllers", "backend/database/migrations", "backend/routes",
                "frontend/src/services", "frontend/src/contexts", "frontend/src/components", "frontend/src/pages",
            ],
            "required_files": [
                {"path": "backend/composer.json", "layer": "backend_core", "purpose": "PHP Composer & Laravel dependencies"},
                {"path": "backend/.env.example", "layer": "backend_core", "purpose": f"Environment config ({db_label})"},
                {"path": "backend/app/Models/Product.php", "layer": "backend_core", "purpose": "Eloquent models"},
                {"path": "backend/database/migrations/2026_01_01_create_tables.php", "layer": "backend_core", "purpose": "Database migrations"},
                {"path": "backend/app/Http/Controllers/ApiController.php", "layer": "backend_services", "purpose": "API controllers"},
                {"path": "backend/routes/api.php", "layer": "backend_entry", "purpose": "Laravel API routes"},
                *fe_react_files,
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {
                "python": [],
                "node": ["react", "react-dom", "react-router-dom", "axios", "vite", "@vitejs/plugin-react"],
            },
            "entry_points": {"backend": "backend/routes/api.php", "frontend": "frontend/src/main.jsx"},
            "api_endpoints": [{"method": "GET", "path": "/api/..."}],
            "contracts": ["Frontend API client paths match Laravel routes/api.php"],
        }
        note = (
            "MANDATORY: Use PHP + Laravel (Composer) ONLY for the backend (DO NOT generate any Python or FastAPI files). "
            "Enumerate composer.json, .env.example, Eloquent models, migrations, controllers, routes/api.php, "
            "all React frontend files, and README.md.\n\n"
        )
        return example_bp, note

    if is_fs and be == "go-http":
        example_bp = {
            "folders": [
                "backend/cmd/server", "backend/internal/config", "backend/internal/db",
                "backend/internal/models", "backend/internal/handlers",
                "frontend/src/services", "frontend/src/contexts", "frontend/src/components", "frontend/src/pages",
            ],
            "required_files": [
                {"path": "backend/go.mod", "layer": "backend_core", "purpose": "Go module manifest"},
                {"path": "backend/.env.example", "layer": "backend_core", "purpose": "Environment variable template"},
                {"path": "backend/internal/config/config.go", "layer": "backend_core", "purpose": "Application settings"},
                {"path": "backend/internal/db/db.go", "layer": "backend_core", "purpose": f"Database connection ({db_label})"},
                {"path": "backend/internal/models/models.go", "layer": "backend_core", "purpose": "Go domain models"},
                {"path": "backend/internal/handlers/handlers.go", "layer": "backend_services", "purpose": "HTTP handlers"},
                {"path": "backend/cmd/server/main.go", "layer": "backend_entry", "purpose": "Go HTTP server & router"},
                *fe_react_files,
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {
                "python": [],
                "node": ["react", "react-dom", "react-router-dom", "axios", "vite", "@vitejs/plugin-react"],
            },
            "entry_points": {"backend": "backend/cmd/server/main.go", "frontend": "frontend/src/main.jsx"},
            "api_endpoints": [{"method": "GET", "path": "/api/..."}],
            "contracts": ["Frontend API client paths match Go HTTP routes"],
        }
        note = (
            "MANDATORY: Use Go ONLY for the backend (DO NOT generate any Python or FastAPI files). "
            "Enumerate go.mod, config.go, db.go, models.go, handlers.go, cmd/server/main.go, "
            "all React frontend files, and README.md.\n\n"
        )
        return example_bp, note

    if fe == "html-css-js" and not stack.get("has_backend"):
        example_bp = {
            "folders": ["css", "js", "assets"],
            "required_files": [
                {"path": "index.html", "layer": "frontend_core", "purpose": "Main HTML5 entry page"},
                {"path": "css/styles.css", "layer": "frontend_ui", "purpose": "Responsive stylesheet"},
                {"path": "js/app.js", "layer": "frontend_ui", "purpose": "Client-side interactivity"},
                {"path": "README.md", "layer": "docs", "purpose": "Usage guide"},
            ],
            "dependencies": {"python": [], "node": []},
            "entry_points": {"frontend": "index.html"},
            "api_endpoints": [],
            "contracts": [],
        }
        note = (
            "MANDATORY: Pure HTML + CSS + JavaScript project ONLY (DO NOT generate Python, FastAPI, or backend files). "
            "Enumerate index.html, all CSS/JS files, and README.md.\n\n"
        )
        return example_bp, note

    if fe == "nextjs" and not stack.get("has_backend"):
        example_bp = {
            "folders": ["src/app", "src/components", "src/lib"],
            "required_files": [
                {"path": "package.json", "layer": "frontend_core", "purpose": "Next.js dependencies & scripts"},
                {"path": "next.config.mjs", "layer": "frontend_core", "purpose": "Next.js configuration"},
                {"path": "tsconfig.json", "layer": "frontend_core", "purpose": "TypeScript configuration"},
                {"path": "src/app/layout.tsx", "layer": "frontend_core", "purpose": "Next.js root layout"},
                {"path": "src/app/globals.css", "layer": "frontend_ui", "purpose": "Global styling"},
                {"path": "src/components/Navbar.tsx", "layer": "frontend_ui", "purpose": "Reusable UI components"},
                {"path": "src/app/page.tsx", "layer": "frontend_ui", "purpose": "Home page"},
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {"python": [], "node": ["next", "react", "react-dom", "typescript"]},
            "entry_points": {"frontend": "src/app/layout.tsx"},
            "api_endpoints": [],
            "contracts": [],
        }
        note = (
            "MANDATORY: Next.js App Router project. Do NOT generate src/main.jsx, src/App.jsx, or Python/FastAPI files.\n"
            "- Add `'use client';` as line 1 of every component or page using React hooks (`useState`, `useEffect`, `useRef`, `useRouter`, etc.) or inline event handlers (`onClick`, `onChange`, `onSubmit`).\n"
            "- Keep component prop names and required/optional props strictly identical between each component definition and every JSX call site.\n"
            "- If any page calls `fetch('/api/...')`, you MUST generate the matching Next.js App Router route handler (`src/app/api/.../route.ts`) in the same project, OR implement the state/auth flow purely with `localStorage`.\n\n"
        )
        return example_bp, note

    if fe == "vue" and not stack.get("has_backend"):
        example_bp = {
            "folders": ["src/components", "src/views", "src/services"],
            "required_files": [
                {"path": "package.json", "layer": "frontend_core", "purpose": "Vue & Vite dependencies"},
                {"path": "vite.config.js", "layer": "frontend_core", "purpose": "Vite Vue configuration"},
                {"path": "index.html", "layer": "frontend_core", "purpose": "HTML entry page"},
                {"path": "src/main.js", "layer": "frontend_core", "purpose": "Vue entry point"},
                {"path": "src/style.css", "layer": "frontend_ui", "purpose": "Global styling"},
                {"path": "src/components/Navbar.vue", "layer": "frontend_ui", "purpose": "Vue UI components"},
                {"path": "src/views/HomeView.vue", "layer": "frontend_ui", "purpose": "Vue view"},
                {"path": "src/App.vue", "layer": "frontend_ui", "purpose": "Root Vue component"},
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {"python": [], "node": ["vue", "vite", "@vitejs/plugin-vue"]},
            "entry_points": {"frontend": "src/main.js"},
            "api_endpoints": [],
            "contracts": [],
        }
        note = "MANDATORY: Vue 3 project ONLY. Do NOT generate React (.jsx/.tsx), src/main.jsx, src/App.jsx, or Python/FastAPI files.\n\n"
        return example_bp, note

    if fe == "angular" and not stack.get("has_backend"):
        example_bp = {
            "folders": ["src/app/components", "src/app/services"],
            "required_files": [
                {"path": "package.json", "layer": "frontend_core", "purpose": "Angular dependencies & scripts"},
                {"path": "angular.json", "layer": "frontend_core", "purpose": "Angular CLI workspace config"},
                {"path": "tsconfig.json", "layer": "frontend_core", "purpose": "TypeScript configuration"},
                {"path": "src/index.html", "layer": "frontend_core", "purpose": "HTML shell"},
                {"path": "src/main.ts", "layer": "frontend_core", "purpose": "Angular bootstrap entry point"},
                {"path": "src/styles.css", "layer": "frontend_ui", "purpose": "Global styling"},
                {"path": "src/app/components/home.component.ts", "layer": "frontend_ui", "purpose": "Feature component"},
                {"path": "src/app/app.component.ts", "layer": "frontend_ui", "purpose": "Root Angular component"},
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {"python": [], "node": ["@angular/core", "@angular/common", "@angular/platform-browser", "typescript"]},
            "entry_points": {"frontend": "src/main.ts"},
            "api_endpoints": [],
            "contracts": [],
        }
        note = "MANDATORY: Angular project ONLY. Do NOT generate React (.jsx/.tsx), src/main.jsx, src/App.jsx, or Python/FastAPI files.\n\n"
        return example_bp, note

    if fe == "svelte" and not stack.get("has_backend"):
        example_bp = {
            "folders": ["src/lib/components"],
            "required_files": [
                {"path": "package.json", "layer": "frontend_core", "purpose": "Svelte & Vite dependencies"},
                {"path": "vite.config.js", "layer": "frontend_core", "purpose": "Vite Svelte configuration"},
                {"path": "index.html", "layer": "frontend_core", "purpose": "HTML entry page"},
                {"path": "src/main.js", "layer": "frontend_core", "purpose": "Svelte entry point"},
                {"path": "src/app.css", "layer": "frontend_ui", "purpose": "Global styling"},
                {"path": "src/lib/components/Navbar.svelte", "layer": "frontend_ui", "purpose": "Svelte component"},
                {"path": "src/App.svelte", "layer": "frontend_ui", "purpose": "Root Svelte component"},
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {"python": [], "node": ["svelte", "vite", "@sveltejs/vite-plugin-svelte"]},
            "entry_points": {"frontend": "src/main.js"},
            "api_endpoints": [],
            "contracts": [],
        }
        note = "MANDATORY: Svelte project ONLY. Do NOT generate React (.jsx/.tsx), src/main.jsx, src/App.jsx, or Python/FastAPI files.\n\n"
        return example_bp, note

    if be == "nestjs" and not is_fs:
        example_bp = {
            "folders": ["src/items", "test"],
            "required_files": [
                {"path": "package.json", "layer": "backend_core", "purpose": "NestJS dependencies & scripts"},
                {"path": "tsconfig.json", "layer": "backend_core", "purpose": "TypeScript config"},
                {"path": ".env.example", "layer": "backend_core", "purpose": "Environment template"},
                {"path": "src/items/items.service.ts", "layer": "backend_services", "purpose": "Business logic service"},
                {"path": "src/items/items.controller.ts", "layer": "backend_entry", "purpose": "REST controller"},
                {"path": "src/items/items.module.ts", "layer": "backend_entry", "purpose": "Feature module"},
                {"path": "src/app.module.ts", "layer": "backend_entry", "purpose": "Root AppModule"},
                {"path": "src/main.ts", "layer": "backend_entry", "purpose": "NestJS bootstrap entry point"},
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {"python": [], "node": ["@nestjs/core", "@nestjs/common", "@nestjs/platform-express", "reflect-metadata", "rxjs"]},
            "entry_points": {"backend": "src/main.ts"},
            "api_endpoints": [{"method": "GET", "path": "/api/..."}],
            "contracts": [],
        }
        note = "MANDATORY: Use NestJS (TypeScript) ONLY. Do NOT generate Python, FastAPI, or React files.\n\n"
        return example_bp, note

    if be == "rust-web" and not is_fs:
        example_bp = {
            "folders": ["src"],
            "required_files": [
                {"path": "Cargo.toml", "layer": "backend_core", "purpose": "Rust dependencies"},
                {"path": ".env.example", "layer": "backend_core", "purpose": "Environment template"},
                {"path": "src/models.rs", "layer": "backend_core", "purpose": "Domain structs"},
                {"path": "src/handlers.rs", "layer": "backend_services", "purpose": "HTTP handlers"},
                {"path": "src/main.rs", "layer": "backend_entry", "purpose": "Rust HTTP server entry point"},
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {"python": [], "node": []},
            "entry_points": {"backend": "src/main.rs"},
            "api_endpoints": [{"method": "GET", "path": "/api/..."}],
            "contracts": [],
        }
        note = "MANDATORY: Use Rust (Cargo) ONLY. Do NOT generate Python, FastAPI, or React files.\n\n"
        return example_bp, note

    if be == "aspnet-core" and not is_fs:
        example_bp = {
            "folders": ["Models", "Controllers"],
            "required_files": [
                {"path": "App.csproj", "layer": "backend_core", "purpose": "ASP.NET Core project file"},
                {"path": "appsettings.json", "layer": "backend_core", "purpose": "App configuration"},
                {"path": "Models/Item.cs", "layer": "backend_core", "purpose": "Domain model"},
                {"path": "Controllers/ItemsController.cs", "layer": "backend_entry", "purpose": "API controller"},
                {"path": "Program.cs", "layer": "backend_entry", "purpose": "ASP.NET Core entry point"},
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {"python": [], "node": []},
            "entry_points": {"backend": "Program.cs"},
            "api_endpoints": [{"method": "GET", "path": "/api/..."}],
            "contracts": [],
        }
        note = "MANDATORY: Use C# / ASP.NET Core ONLY. Do NOT generate Python, FastAPI, or React files.\n\n"
        return example_bp, note

    if fe == "react-vite" and not stack.get("has_backend"):
        example_bp = {
            "folders": ["src/components", "src/pages", "src/contexts", "src/services"],
            "required_files": [
                {"path": "package.json", "layer": "frontend_core", "purpose": "Node dependencies & Vite scripts"},
                {"path": "vite.config.js", "layer": "frontend_core", "purpose": "Vite configuration"},
                {"path": "index.html", "layer": "frontend_core", "purpose": "HTML entry page"},
                {"path": "src/main.jsx", "layer": "frontend_core", "purpose": "React root entry point"},
                {"path": "src/index.css", "layer": "frontend_ui", "purpose": "Global styling"},
                {"path": "src/components/Navbar.jsx", "layer": "frontend_ui", "purpose": "Reusable UI components"},
                {"path": "src/pages/HomePage.jsx", "layer": "frontend_ui", "purpose": "Page views"},
                {"path": "src/App.jsx", "layer": "frontend_ui", "purpose": "Root component & routing"},
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {"python": [], "node": ["react", "react-dom", "vite", "@vitejs/plugin-react"]},
            "entry_points": {"frontend": "src/main.jsx"},
            "api_endpoints": [],
            "contracts": [],
        }
        note = (
            "MANDATORY: Frontend-only project (DO NOT generate Python, FastAPI, or backend files unless explicitly requested). "
            "Enumerate package.json, index.html, src/main.jsx, src/App.jsx, styling, all components/pages, and README.md.\n\n"
        )
        return example_bp, note

    if is_fs and be == "django":
        example_bp = {
            "folders": [
                "backend/config", "backend/core", "backend/core/migrations",
                "frontend/src/services", "frontend/src/contexts", "frontend/src/components", "frontend/src/pages",
            ],
            "required_files": [
                {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "Django & DRF dependencies"},
                {"path": "backend/.env.example", "layer": "backend_core", "purpose": "Environment variable template"},
                {"path": "backend/manage.py", "layer": "backend_core", "purpose": "Django CLI management entry point"},
                {"path": "backend/config/__init__.py", "layer": "backend_core", "purpose": "Project package"},
                {"path": "backend/config/settings.py", "layer": "backend_core", "purpose": f"Django settings ({db_label})"},
                {"path": "backend/config/wsgi.py", "layer": "backend_core", "purpose": "WSGI entry point"},
                {"path": "backend/core/__init__.py", "layer": "backend_core", "purpose": "Core app package"},
                {"path": "backend/core/models.py", "layer": "backend_core", "purpose": "Django ORM models"},
                {"path": "backend/core/serializers.py", "layer": "backend_services", "purpose": "DRF serializers"},
                {"path": "backend/core/views.py", "layer": "backend_services", "purpose": "API views / viewsets"},
                {"path": "backend/core/urls.py", "layer": "backend_entry", "purpose": "Core app URL routes"},
                {"path": "backend/config/urls.py", "layer": "backend_entry", "purpose": "Root URL routing"},
                *fe_react_files,
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {
                "python": ["django", "djangorestframework", "django-cors-headers", "python-dotenv"],
                "node": ["react", "react-dom", "react-router-dom", "axios", "vite", "@vitejs/plugin-react"],
            },
            "entry_points": {"backend": "backend/manage.py", "frontend": "frontend/src/main.jsx"},
            "api_endpoints": [{"method": "GET", "path": "/api/..."}],
            "contracts": ["Frontend API client paths match Django URL routes"],
        }
        note = (
            "MANDATORY: Use Python + Django (with DRF & CORS) for backend and React + Vite for frontend. "
            "Include manage.py, config/settings.py, config/urls.py, models.py, serializers.py, views.py, core/urls.py, "
            "all frontend files, and README.md.\n\n"
        )
        return example_bp, note

    if is_fs and be == "flask":
        example_bp = {
            "folders": [
                "backend/app/models", "backend/app/routes", "backend/app/services",
                "frontend/src/services", "frontend/src/contexts", "frontend/src/components", "frontend/src/pages",
            ],
            "required_files": [
                {"path": "backend/requirements.txt", "layer": "backend_core", "purpose": "Flask dependencies"},
                {"path": "backend/.env.example", "layer": "backend_core", "purpose": "Environment variable template"},
                {"path": "backend/app/config.py", "layer": "backend_core", "purpose": "Flask configuration"},
                {"path": "backend/app/database.py", "layer": "backend_core", "purpose": f"Database setup ({db_label})"},
                {"path": "backend/app/models/__init__.py", "layer": "backend_core", "purpose": "Models export"},
                {"path": "backend/app/models/entities.py", "layer": "backend_core", "purpose": "SQLAlchemy models"},
                {"path": "backend/app/services/domain_service.py", "layer": "backend_services", "purpose": "Business logic"},
                {"path": "backend/app/routes/api.py", "layer": "backend_entry", "purpose": "Flask Blueprint routes"},
                {"path": "backend/app/__init__.py", "layer": "backend_entry", "purpose": "Flask app factory & CORS"},
                {"path": "backend/run.py", "layer": "backend_entry", "purpose": "Server entry point"},
                *fe_react_files,
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {
                "python": ["flask", "flask-cors", "flask-sqlalchemy", "python-dotenv"],
                "node": ["react", "react-dom", "react-router-dom", "axios", "vite", "@vitejs/plugin-react"],
            },
            "entry_points": {"backend": "backend/run.py", "frontend": "frontend/src/main.jsx"},
            "api_endpoints": [{"method": "GET", "path": "/api/..."}],
            "contracts": ["Frontend API client paths match Flask Blueprint routes"],
        }
        note = (
            "MANDATORY: Use Python + Flask for backend and React + Vite for frontend. "
            "Include requirements.txt, run.py, app/__init__.py, config.py, database.py, models, services, routes, "
            "all frontend files, and README.md.\n\n"
        )
        return example_bp, note

    if be == "fastapi" and not is_fs:
        example_bp = {
            "folders": ["app/models", "app/schemas", "app/services", "app/routers", "tests"],
            "required_files": [
                {"path": "requirements.txt", "layer": "backend_core", "purpose": "Python dependencies"},
                {"path": ".env.example", "layer": "backend_core", "purpose": "Environment variable template"},
                {"path": "app/__init__.py", "layer": "backend_core", "purpose": "App package"},
                {"path": "app/config.py", "layer": "backend_core", "purpose": "Settings"},
                {"path": "app/database.py", "layer": "backend_core", "purpose": f"Database engine & session ({db_label})"},
                {"path": "app/models/entities.py", "layer": "backend_core", "purpose": "ORM models"},
                {"path": "app/schemas/schemas.py", "layer": "backend_core", "purpose": "Pydantic schemas"},
                {"path": "app/services/domain_service.py", "layer": "backend_services", "purpose": "Business logic"},
                {"path": "app/routers/items.py", "layer": "backend_entry", "purpose": "API routes"},
                {"path": "app/main.py", "layer": "backend_entry", "purpose": "FastAPI app & router registration"},
                {"path": "tests/test_api.py", "layer": "tests", "purpose": "Pytest API tests"},
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {"python": ["fastapi", "uvicorn", "sqlalchemy", "pydantic-settings", "pytest"], "node": []},
            "entry_points": {"backend": "app/main.py"},
            "api_endpoints": [{"method": "GET", "path": "/api/..."}],
            "contracts": [],
        }
        note = (
            "MANDATORY: Python FastAPI backend project. Enumerate requirements.txt, .env.example, config.py, "
            "database.py, models, schemas, services, routers, main.py, tests, and README.md.\n\n"
        )
        return example_bp, note

    if be == "django" and not is_fs:
        example_bp = {
            "folders": ["config", "core", "tests"],
            "required_files": [
                {"path": "requirements.txt", "layer": "backend_core", "purpose": "Django dependencies"},
                {"path": ".env.example", "layer": "backend_core", "purpose": "Environment variable template"},
                {"path": "manage.py", "layer": "backend_core", "purpose": "Django management CLI"},
                {"path": "config/__init__.py", "layer": "backend_core", "purpose": "Config package"},
                {"path": "config/settings.py", "layer": "backend_core", "purpose": f"Django settings ({db_label})"},
                {"path": "config/wsgi.py", "layer": "backend_core", "purpose": "WSGI entry point"},
                {"path": "core/__init__.py", "layer": "backend_core", "purpose": "Core app package"},
                {"path": "core/models.py", "layer": "backend_core", "purpose": "Django models"},
                {"path": "core/serializers.py", "layer": "backend_services", "purpose": "DRF serializers"},
                {"path": "core/views.py", "layer": "backend_services", "purpose": "Django views / viewsets"},
                {"path": "core/urls.py", "layer": "backend_entry", "purpose": "App URLs"},
                {"path": "config/urls.py", "layer": "backend_entry", "purpose": "Root URLs"},
                {"path": "tests/test_views.py", "layer": "tests", "purpose": "Django tests"},
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {"python": ["django", "djangorestframework", "python-dotenv"], "node": []},
            "entry_points": {"backend": "manage.py"},
            "api_endpoints": [{"method": "GET", "path": "/api/..."}],
            "contracts": [],
        }
        note = (
            "MANDATORY: Python Django project. Enumerate requirements.txt, manage.py, config/settings.py, "
            "config/urls.py, core/models.py, serializers.py, views.py, urls.py, tests, and README.md.\n\n"
        )
        return example_bp, note

    if be == "flask" and not is_fs:
        example_bp = {
            "folders": ["app/models", "app/routes", "app/services", "tests"],
            "required_files": [
                {"path": "requirements.txt", "layer": "backend_core", "purpose": "Flask dependencies"},
                {"path": ".env.example", "layer": "backend_core", "purpose": "Environment variable template"},
                {"path": "app/config.py", "layer": "backend_core", "purpose": "Flask configuration"},
                {"path": "app/database.py", "layer": "backend_core", "purpose": f"Database setup ({db_label})"},
                {"path": "app/models.py", "layer": "backend_core", "purpose": "SQLAlchemy models"},
                {"path": "app/services.py", "layer": "backend_services", "purpose": "Business logic"},
                {"path": "app/routes.py", "layer": "backend_entry", "purpose": "Flask routes Blueprint"},
                {"path": "app/__init__.py", "layer": "backend_entry", "purpose": "App factory"},
                {"path": "run.py", "layer": "backend_entry", "purpose": "Server entry point"},
                {"path": "tests/test_app.py", "layer": "tests", "purpose": "Pytest tests"},
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {"python": ["flask", "flask-cors", "flask-sqlalchemy", "pytest"], "node": []},
            "entry_points": {"backend": "run.py"},
            "api_endpoints": [{"method": "GET", "path": "/api/..."}],
            "contracts": [],
        }
        note = (
            "MANDATORY: Python Flask project. Enumerate requirements.txt, run.py, app/__init__.py, "
            "config.py, database.py, models.py, services.py, routes.py, tests, and README.md.\n\n"
        )
        return example_bp, note

    if be == "spring-boot" and not is_fs:
        example_bp = {
            "folders": [
                "src/main/java/com/app/config",
                "src/main/java/com/app/model",
                "src/main/java/com/app/repository",
                "src/main/java/com/app/service",
                "src/main/java/com/app/controller",
                "src/main/resources",
                "src/test/java/com/app",
            ],
            "required_files": [
                {"path": "pom.xml", "layer": "backend_core", "purpose": "Maven dependencies (Spring Boot 3)"},
                {"path": "src/main/resources/application.properties", "layer": "backend_core", "purpose": f"Spring config ({db_label})"},
                {"path": "src/main/java/com/app/model/Entity.java", "layer": "backend_core", "purpose": "JPA entities"},
                {"path": "src/main/java/com/app/repository/EntityRepository.java", "layer": "backend_core", "purpose": "Spring Data repositories"},
                {"path": "src/main/java/com/app/service/DomainService.java", "layer": "backend_services", "purpose": "Business logic"},
                {"path": "src/main/java/com/app/controller/ApiController.java", "layer": "backend_entry", "purpose": "REST controller"},
                {"path": "src/main/java/com/app/Application.java", "layer": "backend_entry", "purpose": "Spring Boot main class"},
                {"path": "src/test/java/com/app/ApplicationTests.java", "layer": "tests", "purpose": "Spring Boot test"},
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {"python": [], "node": []},
            "entry_points": {"backend": "src/main/java/com/app/Application.java"},
            "api_endpoints": [{"method": "GET", "path": "/api/..."}],
            "contracts": [],
        }
        note = (
            "MANDATORY: Use Java + Spring Boot (Maven) ONLY (DO NOT generate Python or FastAPI files). "
            "Enumerate pom.xml, application.properties, model, repository, service, controller, Application.java, tests, and README.md.\n\n"
        )
        return example_bp, note

    if be == "express" and not is_fs:
        example_bp = {
            "folders": ["src/config", "src/models", "src/middleware", "src/controllers", "src/routes", "tests"],
            "required_files": [
                {"path": "package.json", "layer": "backend_core", "purpose": "Node.js & Express dependencies"},
                {"path": ".env.example", "layer": "backend_core", "purpose": "Environment variable template"},
                {"path": "src/config/db.js", "layer": "backend_core", "purpose": f"Database config ({db_label})"},
                {"path": "src/models/entities.js", "layer": "backend_core", "purpose": "Models/schemas"},
                {"path": "src/middleware/errorHandler.js", "layer": "backend_services", "purpose": "Error middleware"},
                {"path": "src/controllers/itemController.js", "layer": "backend_services", "purpose": "Request handlers"},
                {"path": "src/routes/items.js", "layer": "backend_entry", "purpose": "Express routes"},
                {"path": "src/server.js", "layer": "backend_entry", "purpose": "Express server entry point"},
                {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
            ],
            "dependencies": {"python": [], "node": ["express", "cors", "dotenv"]},
            "entry_points": {"backend": "src/server.js"},
            "api_endpoints": [{"method": "GET", "path": "/api/..."}],
            "contracts": [],
        }
        note = (
            "MANDATORY: Use Node.js + Express ONLY (DO NOT generate Python or FastAPI files). "
            "Enumerate package.json, .env.example, db config, models, middleware, controllers, routes, server.js, and README.md.\n\n"
        )
        return example_bp, note

    ai_ml = list(stack.get("ai_ml") or [])
    if ai_ml and not is_fs and not stack.get("has_frontend"):
        is_rag = any(x in ("rag", "langchain", "llm") for x in ai_ml)
        example_bp = {
            "folders": ["src", "data", "tests"],
            "required_files": [
                {"path": "requirements.txt", "layer": "backend_core", "purpose": "Python ML/RAG dependencies"},
                {"path": ".env.example", "layer": "backend_core", "purpose": "Environment variables & API key template"},
                {"path": "src/__init__.py", "layer": "backend_core", "purpose": "Package marker"},
                {"path": "src/config.py", "layer": "backend_core", "purpose": "Pipeline configuration"},
                {
                    "path": "src/ingest.py" if is_rag else "src/data_loader.py",
                    "layer": "backend_core",
                    "purpose": "Document ingestion & chunking" if is_rag else "Dataset loading & preprocessing",
                },
                {
                    "path": "src/pipeline.py" if is_rag else "src/model.py",
                    "layer": "backend_services",
                    "purpose": "Retrieval & generation pipeline" if is_rag else "Model training & evaluation",
                },
                {"path": "src/main.py", "layer": "backend_entry", "purpose": "CLI / API entry point"},
                {"path": "tests/test_pipeline.py", "layer": "tests", "purpose": "Automated unit tests"},
                {"path": "README.md", "layer": "docs", "purpose": "Setup, data, and usage guide"},
            ],
            "dependencies": {
                "python": ["python-dotenv", "pytest"] + (["langchain"] if "langchain" in ai_ml else ["scikit-learn", "pandas", "numpy"]),
                "node": [],
            },
            "entry_points": {"backend": "src/main.py"},
            "api_endpoints": [],
            "contracts": [],
        }
        note = (
            "MANDATORY: Python AI/ML or RAG project. Include requirements.txt, .env.example, config.py, "
            "data ingestion/preprocessing, training/retrieval pipeline, main.py entry point, tests, and README.md.\n\n"
        )
        return example_bp, note

    # Neutral fallback (never defaults to Python/FastAPI unless explicitly requested!)
    example_bp = {
        "folders": [],
        "required_files": [
            {"path": "README.md", "layer": "docs", "purpose": "Setup & usage documentation"},
        ],
        "dependencies": {"python": [], "node": []},
        "entry_points": {},
        "api_endpoints": [],
        "contracts": [],
    }
    note = (
        "MANDATORY: Match the EXACT languages, frameworks, and databases requested by the user "
        "(DO NOT introduce Python or FastAPI unless explicitly requested). "
        "Enumerate EVERY manifest, entry point, module, configuration file, and README.md in required_files. "
        "Populate entry_points with exact non-empty paths present in required_files.\n\n"
    )
    if stack.get("backend_unspecified"):
        note += (
            "NOTE: A database was mentioned without an explicit backend framework. "
            "Do NOT silently assume Python/FastAPI — clearly state your neutral backend assumption or ask for clarification in prose.\n\n"
        )
    return example_bp, note


def build_project_plan_prompt(
    goal: str,
    stack: dict[str, Any],
    *,
    requirements: Optional[ProjectRequirements] = None,
) -> str:
    eff_reqs = requirements if requirements is not None else extract_structured_requirements(goal, stack)
    use_tw = _stack_uses_tailwind(stack, goal=goal, requirements=eff_reqs)
    want_auth = _stack_requests_auth(stack, goal=goal, requirements=eff_reqs)
    example_bp, categories_note = _build_blueprint_example_for_stack(
        stack,
        use_tailwind=use_tw,
        include_auth=want_auth,
        goal=goal,
        requirements=eff_reqs,
    )
    modules_block = ""
    if eff_reqs.valid and (eff_reqs.modules or eff_reqs.pages or eff_reqs.features):
        modules_block = (
            "MANDATORY STRUCTURED REQUIREMENTS (EVERY single module, page, feature, CRUD operation, "
            "and auth capability MUST be covered in `required_files` — do NOT omit any item):\n"
            f"{eff_reqs.format_for_prompt()}\n\n"
        )
    return (
        f"Design a concise, complete technical architecture plan tailored to this request:\n{goal}\n\n"
        f"{_stack_summary(stack)}\n\n"
        f"{modules_block}"
        "Derive everything dynamically from the user's requirements. Include:\n"
        "1. Core domain entities, database schema, and validation rules\n"
        "2. Exact API endpoints, HTTP methods, request/response JSON contracts (if applicable)\n"
        "3. Exact nested folder structure and file responsibilities\n"
        "4. Required dependencies and environment variables (never hardcode secrets; use .env.example)\n"
        "5. Testing & verification strategy\n\n"
        f"{categories_note}"
        "End with a machine-readable JSON blueprint strictly formatted as:\n"
        "=== BLUEPRINT_JSON ===\n"
        "```json\n"
        + json.dumps(example_bp, indent=2)
        + "\n```\n"
        "Keep prose crisp and actionable."
    )


def get_stack_rules(
    stack: dict[str, Any],
    side: str = "project",
    *,
    use_tailwind: Optional[bool] = None,
    include_auth: Optional[bool] = None,
    goal: str = "",
    requirements: Optional[ProjectRequirements] = None,
) -> str:
    """Returns framework- and stack-specific engineering rules shared across single and batched prompts."""
    if side == "backend":
        backend = str(stack.get("backend") or "backend").lower()
        db_info = _backend_db_driver_info(backend, list(stack.get("databases") or []))
        want_auth = (
            bool(include_auth)
            if include_auth is not None
            else _stack_requests_auth(stack, goal=goal, requirements=requirements)
        )
        base = (
            "- Never hardcode secrets or API keys; use environment variables and provide `backend/.env.example`.\n"
            "- Align all REST endpoints, HTTP methods, and JSON payloads with the architecture plan.\n"
            "- Expose a `GET /api/health` endpoint returning service status.\n"
        )
        if backend == "spring-boot":
            use_gradle = str(stack.get("build_tool") or "").lower() == "gradle"
            build_label = "Gradle (`build.gradle`, `settings.gradle`)" if use_gradle else "Maven (`pom.xml`)"
            manifest_rule = "`build.gradle` + `settings.gradle` (DO NOT emit `pom.xml`)" if use_gradle else "`pom.xml`"
            driver_str = ", ".join(f"`{d}`" for d in db_info["java_drivers"]) or "appropriate database driver"
            auth_rule = (
                "- Authentication requested: include `spring-boot-starter-security`, `SecurityConfig.java`, and `BCryptPasswordEncoder`.\n"
                if want_auth
                else ""
            )
            return base + (
                f"- Use Spring Boot 3.2.x (Java 17, {build_label}), `spring-boot-starter-web`, `spring-boot-starter-data-jpa`, "
                f"`spring-boot-starter-validation`, {driver_str}, and `spring-boot-starter-test`. Avoid Lombok.\n"
                "- Use `jakarta.persistence.*` and `jakarta.validation.constraints.*`.\n"
                f"- {db_info['env_rule']}\n"
                f"{auth_rule}"
                f"- Include entity, DTOs, repository, service, REST controller for every requested module, CorsConfig (allowing `http://localhost:5173`), "
                f"GlobalExceptionHandler (`@RestControllerAdvice`), HealthController (`GET /api/health`), `application.properties`, {manifest_rule}, and a controller test (`backend/src/test/java/com/app/controller/ApiControllerTest.java`).\n"
            )
        if backend in ("fastapi", "express", "django", "flask"):
            from app.agent.backend_design_system import build_backend_architecture_rules

            rules = build_backend_architecture_rules(
                backend,
                db_info=db_info,
                want_auth=want_auth,
            )
            if rules:
                return base + rules
        if backend == "go-http":
            return base + (
                "- Use idiomatic Go with `go.mod`, structured `internal/` packages, CORS middleware, error handling, "
                "env-based config, and `cmd/server/main.go`.\n"
            )
        if backend == "laravel":
            return base + (
                "- Use PHP Laravel with `composer.json`, Eloquent models, migrations, controllers, `routes/api.php`, "
                "and validation.\n"
            )
        return base

    if side == "frontend":
        from app.agent.ui_design_system import build_ui_enhancement_rules

        tw = _stack_uses_tailwind(stack) if use_tailwind is None else bool(use_tailwind)
        style_rule = (
            "- For Tailwind CSS styling: declare `tailwindcss`, `postcss`, and `autoprefixer` in `frontend/package.json`, "
            "include `frontend/tailwind.config.js` and `frontend/postcss.config.js`, and import `./index.css` in `frontend/src/main.jsx`.\n"
            if tw
            else "- For styling: use clean, responsive plain CSS imported directly in `frontend/src/main.jsx` "
            "(do NOT use `@tailwind` or `@apply` directives unless `tailwindcss`, `postcss`, `autoprefixer`, "
            "`tailwind.config.js`, and `postcss.config.js` are all included).\n"
        )
        ui_rules = build_ui_enhancement_rules(goal, stack, use_tailwind=tw)
        return (
            "- NEVER use CDN React/Babel imports (no unpkg, jsdelivr, cdnjs, esm.sh, text/babel).\n"
            "- Use normal ES module imports and declare every dependency in `frontend/package.json`.\n"
            "- Every relative import MUST resolve to an exact file you output.\n"
            "- Mount `<BrowserRouter>` ONLY ONCE (in `main.jsx` OR `App.jsx`, NEVER nested in both).\n"
            "- Include a navigation bar with real `<Link>`/`<NavLink>` (or working state/route buttons) connecting ALL pages, and wire every page into `<Routes>`. NEVER render literal `&lt;Link&gt;`/`&lt;NavLink&gt;` text or analyzer-cheat comments.\n"
            "- Never hardcode `dummy-token`, `mock-token`, or fake auth; login forms must call the real auth API and logout must clear auth state.\n"
            "- Use ONE consistent `localStorage` key (e.g., `access_token`) across `api.js` and auth context, and export `{ user, token, loading, login, logout }` from auth context.\n"
            "- Match every `services/api.js` function signature (object vs positional parameters) EXACTLY in all pages/components (e.g., if `login({ email, password })`, always pass an object).\n"
            "- When `services/api.js` already unwraps `response.data`, callers MUST use the returned value directly (NEVER access `res.data` again), pass scalar values when a service wraps `{ quantity }` or expects a plain string like `getAll(search)`, and let `login()`/`register()` throw on failure (or check return value) before calling `navigate('/')`.\n"
            "- Every form's `<input>`/`<select>` fields and `<button type=\"submit\">` MUST be rendered INSIDE its visible `<form onSubmit={...}>` (NEVER inside a hidden form).\n"
            "- Match starter UI component props EXACTLY (e.g., `<StatCard label=\"...\" value=\"...\" subtitle=\"...\" accent=\"...\" />`).\n"
            "- Include reusable components, pages, API service layer matching the backend contract, and loading/empty/error states.\n"
            f"{style_rule}"
            f"{ui_rules}"
            "- Include `frontend/package.json`, `frontend/vite.config.js` (if Vite, proxying `/api` to `process.env.VITE_API_PROXY_TARGET || 'http://localhost:8000'`), `frontend/index.html`, "
            "`frontend/src/main.jsx`, `frontend/src/App.jsx`, services, components, and pages.\n"
        )

    # Single-stack / general project rules
    fe_kind = str(stack.get("frontend") or "").lower()
    single_ui_rules = ""
    if fe_kind in ("react", "react-vite", "nextjs", "vite", "react-native", "expo"):
        from app.agent.ui_design_system import build_ui_enhancement_rules

        tw = _stack_uses_tailwind(stack) if use_tailwind is None else bool(use_tailwind)
        single_ui_rules = build_ui_enhancement_rules(goal, stack, use_tailwind=tw)
    return (
        "- Choose the idiomatic folder structure, language, dependencies, config files, tests, and `.env.example` "
        "matching the user's request.\n"
        "- If Python: include `requirements.txt`, modular code, and pytest tests.\n"
        "- If JS/TS/React/Vite/Next/Vue/Angular: include `package.json` and NEVER use CDN React/Babel imports.\n"
        f"{single_ui_rules}"
        "- If AI/ML or RAG: include clean data loading/preprocessing, training or indexing pipeline, inference/query module, and tests.\n"
        "- Never hardcode secrets. Zero TODOs or placeholder stubs.\n"
    )


def build_backend_prompt(goal: str, stack: dict[str, Any], plan_text: str) -> str:
    backend = stack.get("backend") or "backend"
    dbs = ", ".join(stack.get("databases") or []) or "appropriate database"
    return (
        f"Generate the COMPLETE `{backend}` backend files (with {dbs}) for:\n{goal}\n\n"
        f"Architecture plan:\n{plan_text}\n\n"
        "STRICT RULES:\n"
        "- Prefix EVERY file with:\n"
        "=== FILE: backend/relative/path.ext ===\n"
        "```lang\n<complete working code>\n```\n"
        "- Zero TODOs, zero placeholders, zero '// ... existing code'.\n"
        f"{get_stack_rules(stack, 'backend', goal=goal)}"
    )


def build_frontend_prompt(goal: str, stack: dict[str, Any], plan_text: str) -> str:
    fe = stack.get("frontend") or "react-vite"
    use_tw = _stack_uses_tailwind(stack, goal=goal)
    return (
        f"Generate the COMPLETE `{fe}` frontend files for:\n{goal}\n\n"
        f"Architecture plan:\n{plan_text}\n\n"
        "STRICT RULES:\n"
        "- Prefix EVERY file with:\n"
        "=== FILE: frontend/relative/path.ext ===\n"
        "```lang\n<complete working code>\n```\n"
        f"{get_stack_rules(stack, 'frontend', use_tailwind=use_tw, goal=goal)}"
        "- Zero TODOs or placeholders."
    )


def build_single_project_prompt(goal: str, stack: dict[str, Any], plan_text: str) -> str:
    return (
        f"Generate ALL complete, connected files for this project:\n{goal}\n\n"
        f"{_stack_summary(stack)}\n\n"
        f"Architecture plan:\n{plan_text}\n\n"
        "STRICT RULES:\n"
        "- Prefix EVERY file with:\n"
        "=== FILE: relative/path.ext ===\n"
        "```lang\n<complete working code>\n```\n"
        f"{get_stack_rules(stack, 'project', goal=goal)}"
    )


def _make_frontend_check(
    check: str,
    category: str,
    source_files: list[str],
    status: str,
    reason: str,
) -> dict[str, Any]:
    return {
        "check": check,
        "category": category,
        "source_files": sorted(dict.fromkeys(source_files)),
        "status": status,  # PASS | FAIL | NOT_VERIFIABLE
        "reason": reason,
    }


def validate_frontend_runtime_and_styling(
    files: dict[str, str],
    *,
    requested_pages: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Validates React runtime architecture, CSS/Tailwind configuration, Auth UI, and navigation (P0-4).

    Never requires Tailwind when plain CSS is used. Never treats missing evidence as PASS.
    """
    norm_files = {
        _norm_bp_path(p): (c or "")
        for p, c in (files or {}).items()
        if not str(p).lower().endswith("verification_report.md")
    }
    fe_files = {
        p: c for p, c in norm_files.items()
        if p.startswith("frontend/") or (not p.startswith("backend/") and Path(p).suffix.lower() in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".css", ".scss", ".html", ".json"))
    }
    js_files = {p: c for p, c in fe_files.items() if Path(p).suffix.lower() in (".js", ".jsx", ".ts", ".tsx", ".mjs")}
    css_files = {p: c for p, c in fe_files.items() if Path(p).suffix.lower() in (".css", ".scss")}

    results: list[dict[str, Any]] = []
    affected_files: set[str] = set()

    def _add(check: str, category: str, src: list[str], status: str, reason: str) -> None:
        results.append(_make_frontend_check(check, category, src, status, reason))
        if status in ("FAIL", "NOT_VERIFIABLE"):
            for fp in src:
                affected_files.add(fp)

    # 1. React Router validation (no nested / duplicate routers including aliased imports, valid route config)
    rrd_import_re = re.compile(
        r"""import\s*\{([^}]+)\}\s*from\s*['"]react-router-dom['"]""",
        re.MULTILINE,
    )
    router_provider_re = re.compile(r"<\s*RouterProvider\b")
    router_files: list[str] = []
    same_file_nested: list[str] = []
    for p, c in sorted(js_files.items()):
        local_router_names = {"BrowserRouter", "HashRouter", "MemoryRouter"}
        for m_imp in rrd_import_re.finditer(c):
            for raw_item in m_imp.group(1).split(","):
                m_alias = re.match(
                    r"^\s*(?:BrowserRouter|HashRouter|MemoryRouter)\s+as\s+([A-Za-z_$][\w$]*)\s*$",
                    raw_item,
                )
                if m_alias:
                    local_router_names.add(m_alias.group(1))
        name_alt = "|".join(re.escape(n) for n in sorted(local_router_names))
        file_router_re = re.compile(rf"<\s*({name_alt})\b")
        hits = file_router_re.findall(c) + router_provider_re.findall(c)
        if hits:
            router_files.append(p)
            if len(hits) > 1:
                same_file_nested.append(p)
    if router_files:
        if len(router_files) > 1 or same_file_nested:
            bad = sorted(set(router_files) | set(same_file_nested))
            _add(
                "react_router_no_nesting",
                "router",
                bad,
                "FAIL",
                f"Nested or duplicate React Router provider detected in: {', '.join(bad)}. "
                "Render <BrowserRouter> only once (either main.jsx or App.jsx).",
            )
        else:
            _add(
                "react_router_no_nesting",
                "router",
                router_files,
                "PASS",
                f"Single router provider configured in {router_files[0]}.",
            )
        all_js_text = "\n".join(js_files.values())
        has_routes_def = bool(
            re.search(r"<\s*Routes\b", all_js_text) and re.search(r"<\s*Route\b", all_js_text)
        ) or bool(re.search(r"\bcreateBrowserRouter\s*\(", all_js_text))
        if not has_routes_def:
            _add(
                "react_router_config",
                "router",
                router_files,
                "FAIL",
                "Router provider is mounted but no <Routes>/<Route> definitions or createBrowserRouter() were found.",
            )
        else:
            _add(
                "react_router_config",
                "router",
                router_files,
                "PASS",
                "Router route definitions detected.",
            )

    # 2. CSS import and Tailwind/plain-CSS validation
    if css_files:
        entry_candidates = [
            p for p in js_files
            if Path(p).name.lower() in ("main.jsx", "main.tsx", "main.js", "main.ts", "index.jsx", "index.tsx", "app.jsx", "app.tsx")
        ]
        css_imported_files: list[str] = []
        for p in entry_candidates:
            if re.search(r"""import\s+["'][^"']+\.(?:css|scss)["']""", js_files[p]):
                css_imported_files.append(p)
        if not css_imported_files:
            # Also check any other JS file importing CSS (e.g., layout.tsx)
            css_imported_files = [
                p for p, c in js_files.items()
                if re.search(r"""import\s+["'][^"']+\.(?:css|scss)["']""", c)
            ]
        if not css_imported_files:
            _add(
                "css_imported",
                "styling",
                sorted(css_files.keys()) + sorted(entry_candidates)[:2],
                "FAIL",
                f"CSS file(s) exist ({', '.join(sorted(css_files.keys())[:4])}) but are never imported by the app entry point.",
            )
        else:
            _add(
                "css_imported",
                "styling",
                css_imported_files,
                "PASS",
                f"Stylesheet imported in {', '.join(css_imported_files[:3])}.",
            )

        # Check Tailwind directives AND Tailwind utility classes in JSX vs dependencies & config
        from app.agent.ui_design_system import detect_jsx_tailwind_usage

        tw_directive_files = sorted(
            p for p, c in css_files.items()
            if re.search(r"@tailwind\b|@apply\b", c)
        )
        tw_jsx_hits = detect_jsx_tailwind_usage(js_files)
        if tw_directive_files or tw_jsx_hits:
            pkg_p = next((p for p in fe_files if Path(p).name.lower() == "package.json"), None)
            deps_all: set[str] = set()
            if pkg_p:
                try:
                    pkg_obj = json.loads(fe_files[pkg_p])
                    deps_all = {
                        str(k).lower()
                        for k in {
                            **(pkg_obj.get("dependencies") or {}),
                            **(pkg_obj.get("devDependencies") or {}),
                        }
                    }
                except Exception:
                    deps_all = set()
            missing_tw_deps = [d for d in ("tailwindcss", "postcss", "autoprefixer") if d not in deps_all]
            has_tw_vite_plugin = "@tailwindcss/vite" in deps_all
            has_tw_cfg = any(Path(p).name.lower().startswith("tailwind.config.") for p in fe_files)
            has_postcss_cfg = any(Path(p).name.lower().startswith("postcss.config.") for p in fe_files)
            tw_problems: list[str] = []
            if not tw_directive_files:
                tw_problems.append("missing @tailwind base/components/utilities directives in CSS")
            if not has_tw_vite_plugin:
                if missing_tw_deps:
                    tw_problems.append(f"missing package.json dep(s): {', '.join(missing_tw_deps)}")
                if not has_tw_cfg:
                    tw_problems.append("missing tailwind.config.js/cjs/ts")
                if not has_postcss_cfg:
                    tw_problems.append("missing postcss.config.js/cjs/mjs")
            if tw_problems:
                src = sorted(set(tw_directive_files) | set(tw_jsx_hits.keys())) + ([pkg_p] if pkg_p else [])
                reason_subject = (
                    f"Tailwind directives used in {', '.join(tw_directive_files)}"
                    if tw_directive_files
                    else f"Tailwind utility classes used in {', '.join(sorted(tw_jsx_hits.keys())[:4])}"
                )
                _add(
                    "tailwind_config",
                    "styling",
                    src,
                    "FAIL",
                    f"{reason_subject} but incomplete setup: {'; '.join(tw_problems)}.",
                )
            else:
                _add(
                    "tailwind_config",
                    "styling",
                    tw_directive_files + ([pkg_p] if pkg_p else []),
                    "PASS",
                    "Tailwind CSS dependencies and configuration files are complete.",
                )
        else:
            _add(
                "tailwind_config",
                "styling",
                sorted(css_files.keys()),
                "PASS",
                "Plain CSS styling used (Tailwind not required).",
            )

    # 2b. Undefined JSX component references (e.g. <Badge> used without importing Badge)
    jsx_files = {p: c for p, c in js_files.items() if Path(p).suffix.lower() in (".jsx", ".tsx")}
    if jsx_files:
        _jsx_builtins = frozenset({"React", "Fragment", "Suspense", "StrictMode", "Profiler", "Promise", "Error", "Map", "Set", "Array", "Object"})
        undef_issues: list[str] = []
        undef_files: list[str] = []
        for p, src in sorted(jsx_files.items()):
            cleaned = re.sub(r"/\*[\s\S]*?\*/", "", src)
            cleaned = re.sub(r"(?m)//.*$", "", cleaned)
            used_tags = set(re.findall(r"(?<![A-Za-z0-9_])<([A-Z][A-Za-z0-9_]*)\b", cleaned))
            if not used_tags:
                continue
            declared_syms: set[str] = set(_jsx_builtins)
            for m in re.finditer(r"\bimport\s+(?:type\s+)?([^;'\"]+?)\s+from\s+['\"][^'\"]+['\"]", cleaned):
                clause = m.group(1)
                brace_m = re.search(r"\{([^}]*)\}", clause)
                if brace_m:
                    for part in brace_m.group(1).split(","):
                        tok = part.strip()
                        if not tok:
                            continue
                        if tok.startswith("type "):
                            tok = tok[5:].strip()
                        tok = re.split(r"\s+as\s+", tok)[-1].strip()
                        if tok:
                            declared_syms.add(tok)
                    clause_no_brace = clause[:brace_m.start()] + clause[brace_m.end():]
                else:
                    clause_no_brace = clause
                for part in clause_no_brace.split(","):
                    tok = part.strip()
                    if not tok:
                        continue
                    tok = re.split(r"\s+as\s+", tok)[-1].strip()
                    if tok and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", tok):
                        declared_syms.add(tok)
            for m in re.finditer(r"\b(?:function|const|let|var|class)\s+([A-Z][A-Za-z0-9_]*)\b", cleaned):
                declared_syms.add(m.group(1))
            # Support dynamic tag alias props like `tag: Tag = 'div'` or `as: Tag = 'h1'`
            for m in re.finditer(r"\b(?:as|tag|component)\s*:\s*([A-Z][A-Za-z0-9_]*)\b", cleaned):
                declared_syms.add(m.group(1))
            # Support destructured component props like `function Foo({ Icon, Badge })`
            for m in re.finditer(r"\(\s*\{([^}]*)\}", cleaned):
                for part in m.group(1).split(","):
                    tok = part.strip().split("=")[0].strip()
                    tok = tok.split(":")[-1].strip()
                    if tok and re.match(r"^[A-Z][A-Za-z0-9_]*$", tok):
                        declared_syms.add(tok)
            missing = sorted(t for t in used_tags if t not in declared_syms)
            if missing:
                undef_files.append(p)
                undef_issues.append(f"{p}: {', '.join(missing[:6])}")
        if undef_issues:
            _add(
                "jsx_undefined_components",
                "imports",
                undef_files,
                "FAIL",
                f"Undefined JSX component reference(s) (missing import or declaration): {'; '.join(undef_issues[:4])}.",
            )
        else:
            _add(
                "jsx_undefined_components",
                "imports",
                sorted(jsx_files.keys())[:3],
                "PASS",
                "All referenced JSX components are imported or declared.",
            )

    # 2b. Next.js App Router 'use client' & local API route checks
    from app.sandbox.universal_verifier import (
        _NEXT_CLIENT_HOOK_RE,
        _NEXT_INLINE_HANDLER_RE,
        _NEXT_SERVER_ONLY_EXPORT_RE,
        _NEXT_USE_CLIENT_DIRECTIVE_RE,
        is_nextjs_app_router_project,
    )

    if is_nextjs_app_router_project(norm_files):
        missing_uc_files: list[str] = []
        missing_uc_notes: list[str] = []
        for p, c in sorted(js_files.items()):
            np = p.replace("\\", "/").lstrip("./").lower()
            if Path(np).suffix not in (".tsx", ".jsx"):
                continue
            if "/api/" in f"/{np}" or re.search(r"(?:^|/)(?:src/)?app/layout\.(?:tsx|jsx)$", np):
                continue
            if not re.search(r"(?:^|/)(?:src/)?(?:app|components)/", np):
                continue
            if _NEXT_USE_CLIENT_DIRECTIVE_RE.match(c or ""):
                continue
            uses_client_api = bool(
                _NEXT_CLIENT_HOOK_RE.search(c or "") or _NEXT_INLINE_HANDLER_RE.search(c or "")
            )
            if not uses_client_api:
                continue
            missing_uc_files.append(p)
            if _NEXT_SERVER_ONLY_EXPORT_RE.search(c or ""):
                missing_uc_notes.append(f"{p} (mixes server-only export with client hooks/handlers)")
            else:
                missing_uc_notes.append(p)
        if missing_uc_files:
            _add(
                "nextjs_use_client",
                "runtime",
                missing_uc_files,
                "FAIL",
                f"Next.js App Router component(s) use client hooks or inline event handlers without 'use client': {', '.join(missing_uc_notes[:5])}.",
            )
        else:
            _add(
                "nextjs_use_client",
                "runtime",
                sorted(js_files.keys())[:3],
                "PASS",
                "All interactive Next.js App Router components declare 'use client'.",
            )

        # In frontend-only Next.js projects, verify fetch('/api/...') targets have route handlers
        has_separate_backend = any(
            p.startswith("backend/") or Path(p).suffix.lower() in (".py", ".java", ".go", ".rs", ".rb", ".php", ".cs")
            for p in norm_files
        )
        if not has_separate_backend:
            route_patterns: list[re.Pattern[str]] = []
            for p in norm_files:
                np = p.replace("\\", "/").lstrip("./")
                m_rt = re.search(r"(?:^|/)(?:src/)?app/(api/.+)/route\.(?:ts|tsx|js|jsx|mjs)$", np, re.IGNORECASE)
                if not m_rt:
                    continue
                segs = [re.escape(s) if not (s.startswith("[") and s.endswith("]")) else r"[^/]+" for s in m_rt.group(1).split("/")]
                route_patterns.append(re.compile(r"^/" + "/".join(segs) + r"/?$", re.IGNORECASE))

            missing_api_calls: dict[str, list[str]] = {}
            for p, c in sorted(js_files.items()):
                for m_fetch in re.finditer(r"""\bfetch\s*\(\s*[`'"](/api/[^`'"?#]+)[`'"]""", c or ""):
                    ep = m_fetch.group(1).rstrip("/") or "/api"
                    ep_norm = re.sub(r"\$\{[^}]+\}", "param", ep)
                    if not any(rp.match(ep_norm) for rp in route_patterns):
                        missing_api_calls.setdefault(ep, []).append(p)
            if missing_api_calls:
                missing_summary = "; ".join(
                    f"{ep} (called in {', '.join(sorted(set(srcs))[:2])})"
                    for ep, srcs in sorted(missing_api_calls.items())[:5]
                )
                affected_api_files = sorted({fp for srcs in missing_api_calls.values() for fp in srcs})
                _add(
                    "nextjs_api_routes_exist",
                    "api_contract",
                    affected_api_files,
                    "FAIL",
                    f"Frontend calls Next.js API route(s) that do not exist: {missing_summary}. Implement matching src/app/api/.../route.ts handlers or use localStorage.",
                )
            elif any(re.search(r"""\bfetch\s*\(\s*[`'"]/api/""", c or "") for c in js_files.values()):
                _add(
                    "nextjs_api_routes_exist",
                    "api_contract",
                    sorted(js_files.keys())[:3],
                    "PASS",
                    "All Next.js /api/* fetch targets have matching App Router route handlers.",
                )

    # 3. Authentication UI validation (fake tokens, login API, logout clears state, protected routes)
    fake_tok_files = sorted(p for p, c in js_files.items() if _FAKE_TOKEN_RE.search(c))
    if fake_tok_files:
        _add(
            "auth_ui_no_fake_token",
            "auth_ui",
            fake_tok_files,
            "FAIL",
            f"Hardcoded fake/dummy authentication token detected in: {', '.join(fake_tok_files)}.",
        )

    login_files = sorted(p for p in js_files if re.search(r"login", Path(p).stem, re.IGNORECASE))
    auth_ctx_files = sorted(p for p in js_files if "authcontext" in Path(p).stem.lower() or "authprovider" in js_files[p].lower())
    api_ctx_files = sorted(
        set(auth_ctx_files)
        | {
            p for p in js_files
            if "context" in p.lower() or "createContext(" in js_files[p]
        }
    )
    if login_files:
        login_text = "\n".join(js_files[p] for p in login_files)
        ctx_text = "\n".join(js_files[p] for p in api_ctx_files)
        calls_real_api = bool(
            re.search(r"authService\.login\s*\(|/auth/login|fetch\s*\([^)]*login", login_text + "\n" + ctx_text, re.IGNORECASE)
        )
        if not calls_real_api:
            _add(
                "auth_ui_login_api",
                "auth_ui",
                login_files + auth_ctx_files,
                "FAIL",
                f"Login UI ({', '.join(login_files)}) does not call the backend authentication API (authService.login / /auth/login).",
            )
        else:
            _add(
                "auth_ui_login_api",
                "auth_ui",
                login_files + auth_ctx_files,
                "PASS",
                "Login flow calls backend authentication API.",
            )

    if auth_ctx_files:
        ctx_all = "\n".join(js_files[p] for p in auth_ctx_files)
        if re.search(r"\blogout\b", ctx_all):
            clears_state = bool(
                re.search(r"localStorage\.removeItem|sessionStorage\.removeItem|localStorage\.clear", ctx_all)
                and re.search(r"setUser\s*\(\s*null\s*\)|setToken\s*\(\s*null\s*\)|setAuth\s*\(\s*null\s*\)|setCurrentUser\s*\(\s*null\s*\)", ctx_all)
            )
            if not clears_state:
                _add(
                    "auth_ui_logout_clears_state",
                    "auth_ui",
                    auth_ctx_files,
                    "FAIL",
                    f"logout() in {', '.join(auth_ctx_files)} does not clear both stored token and React auth state.",
                )
            else:
                _add(
                    "auth_ui_logout_clears_state",
                    "auth_ui",
                    auth_ctx_files,
                    "PASS",
                    "logout() clears stored token and auth state.",
                )

    guard_files = sorted(
        p for p, c in js_files.items()
        if re.search(r"\b(?:ProtectedRoute|PrivateRoute|RequireAuth)\b", c)
        and Path(p).name.lower() not in ("app.jsx", "app.tsx")
    )
    if guard_files:
        guard_ok = any(
            re.search(r"\b(?:user|token|isAuthenticated)\b", js_files[p])
            and re.search(r"Navigate|redirect|/login", js_files[p])
            for p in guard_files
        )
        _add(
            "auth_ui_protected_routes",
            "auth_ui",
            guard_files,
            "PASS" if guard_ok else "FAIL",
            "Protected route guard checks auth state and redirects unauthenticated users."
            if guard_ok
            else f"Protected route guard in {', '.join(guard_files)} does not check auth state and redirect to /login.",
        )

    # 4. Navigation & route reachability validation
    page_files = sorted(
        p for p in js_files
        if "/pages/" in f"/{p.lower()}" or "/views/" in f"/{p.lower()}"
    )
    total_pages = max(len(page_files), len(requested_pages or []))
    if total_pages > 2 and js_files:
        def _strip_js_comments(src_text: str) -> str:
            no_block = re.sub(r"/\*[\s\S]*?\*/", " ", src_text or "")
            return re.sub(r"(?<!:)//[^\n]*", " ", no_block)

        escaped_nav_cheat = sorted(
            p for p, c in js_files.items()
            if re.search(r"&lt;\s*/?\s*(?:Link|NavLink)\b", c or "")
        )
        if escaped_nav_cheat:
            _add(
                "navigation_no_escaped_tags",
                "navigation",
                escaped_nav_cheat,
                "FAIL",
                f"Rendered literal escaped '&lt;Link&gt;'/'&lt;NavLink&gt;' text in {', '.join(escaped_nav_cheat[:4])}. Use real React Router components or clean buttons.",
            )
        cleaned_js_map = {p: _strip_js_comments(c) for p, c in js_files.items()}
        all_js_text = "\n".join(cleaned_js_map.values())
        nav_link_count = len(re.findall(r"<\s*(?:Link|NavLink)\b", all_js_text))
        page_nav_files = [
            p for p, c in cleaned_js_map.items()
            if re.search(r"<\s*(?:Link|NavLink)\b", c) or re.search(r"\bnavigate\s*\(", c)
        ]
        # Exclude login-only redirect so a Login navigate('/dashboard') doesn't mask missing app navigation
        non_login_nav = [p for p in page_nav_files if "login" not in Path(p).stem.lower()]
        if not (nav_link_count >= 2 or len(non_login_nav) >= 1):
            _add(
                "navigation_present",
                "navigation",
                sorted(p for p in js_files if Path(p).name.lower() in ("app.jsx", "app.tsx")) or page_files[:4],
                "FAIL",
                f"Project has {total_pages} pages but no navigation links (<Link>/<NavLink>) or Navbar/Sidebar component connecting them.",
            )
        else:
            _add(
                "navigation_present",
                "navigation",
                non_login_nav or page_nav_files[:3],
                "PASS",
                "Navigation controls detected for multi-page application.",
            )

    # Check every page file (and requested page) is wired into a router <Route> / import
    app_router_files = sorted(
        p for p, c in js_files.items()
        if Path(p).name.lower() in ("app.jsx", "app.tsx", "routes.jsx", "routes.tsx", "router.jsx", "router.tsx")
        or re.search(r"<\s*Routes\b|createBrowserRouter\s*\(", c)
    )
    if page_files and app_router_files:
        router_text = "\n".join(js_files[p] for p in app_router_files)
        unreachable: list[str] = []
        for pf in page_files:
            stem = Path(pf).stem
            if not re.search(rf"\b{re.escape(stem)}\b", router_text):
                unreachable.append(pf)
        if unreachable:
            _add(
                "pages_routed",
                "navigation",
                unreachable + app_router_files,
                "FAIL",
                f"Unreachable page(s) not wired into router ({', '.join(app_router_files)}): {', '.join(unreachable)}.",
            )
        else:
            _add(
                "pages_routed",
                "navigation",
                app_router_files + page_files,
                "PASS",
                f"All {len(page_files)} page(s) are wired into the application router.",
            )

    failed_results = [r for r in results if r["status"] == "FAIL"]
    not_verifiable_results = [r for r in results if r["status"] == "NOT_VERIFIABLE"]
    pass_count = sum(1 for r in results if r["status"] == "PASS")
    return {
        "valid": not failed_results and not not_verifiable_results,
        "results": results,
        "failed_results": failed_results,
        "not_verifiable_results": not_verifiable_results,
        "affected_files": sorted(affected_files),
        "summary": {
            "pass": pass_count,
            "fail": len(failed_results),
            "not_verifiable": len(not_verifiable_results),
        },
    }


DEFAULT_JS_EXTENSIONS: tuple[str, ...] = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".css", ".json")
DEFAULT_JS_INDEX_EXTENSIONS: tuple[str, ...] = (".js", ".jsx", ".ts", ".tsx")


def resolve_relative_js_module(
    source_path: str,
    spec: str,
    all_files: set[str],
    *,
    extensions: Optional[tuple[str, ...]] = None,
    index_extensions: Optional[tuple[str, ...]] = None,
) -> Optional[str]:
    """Canonical relative JS/TS/CSS/JSON module resolver handling ./, ../, and /index.*."""
    if not source_path or not spec or not all_files:
        return None
    src_dir = Path(source_path).parent
    raw_target = (src_dir / spec).as_posix()
    parts: list[str] = []
    for seg in raw_target.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if parts:
                parts.pop()
        else:
            parts.append(seg)
    base = "/".join(parts)
    exts = DEFAULT_JS_EXTENSIONS if extensions is None else extensions
    idx_exts = DEFAULT_JS_INDEX_EXTENSIONS if index_extensions is None else index_extensions
    candidates = [base] + [f"{base}{ext}" for ext in exts] + [f"{base}/index{ext}" for ext in idx_exts]
    for cand in candidates:
        if cand in all_files:
            return cand
    return None


def _resolve_relative_import(source_path: str, imp: str, all_files: set[str]) -> bool:
    return (
        resolve_relative_js_module(
            source_path,
            imp,
            all_files,
            extensions=(".js", ".jsx", ".ts", ".tsx", ".css", ".json"),
            index_extensions=(".js", ".jsx", ".ts"),
        )
        is not None
    )


def verify_project_files(files: dict[str, str], stack: dict[str, Any]) -> dict[str, Any]:
    """Performs general-purpose static verification across ANY generated language/stack.

    Never executes arbitrary generated code directly on the host.
    """
    checks: list[dict[str, Any]] = []
    issues: list[str] = []
    file_set = set(files.keys())

    def add_check(name: str, passed: bool, detail: str, *, required: bool = True) -> None:
        checks.append({"name": name, "passed": passed, "detail": detail, "required": required})
        if not passed and required:
            issues.append(f"{name}: {detail}")

    # 1. Basic non-empty project sanity
    add_check(
        "files_generated",
        len(files) >= 2 and all(bool(v.strip()) for v in files.values()),
        f"{len(files)} non-empty file(s) generated" if files else "No files generated",
    )

    add_check(
        "readme_present",
        any(p.lower().endswith("readme.md") for p in file_set),
        "README.md included" if any(p.lower().endswith("readme.md") for p in file_set) else "Missing README.md",
        required=False,
    )

    # 2. Frontend checks (when frontend files exist)
    fe_prefix = "frontend/" if any(p.startswith("frontend/") for p in file_set) else ""
    pkg_path = f"{fe_prefix}package.json" if f"{fe_prefix}package.json" in file_set else ("package.json" if "package.json" in file_set else None)
    if stack.get("has_frontend") or pkg_path:
        cdn_hits = [
            path
            for path, content in files.items()
            if path.endswith((".html", ".js", ".jsx", ".ts", ".tsx"))
            and any(pat.search(content) for pat in CDN_REACT_PATTERNS)
        ]
        add_check(
            "no_cdn_react_imports",
            len(cdn_hits) == 0,
            "No CDN React/Babel imports found" if not cdn_hits else f"CDN imports detected in: {', '.join(cdn_hits)}",
        )

        if pkg_path:
            pkg_ok = False
            pkg_detail = f"{pkg_path} invalid"
            try:
                pkg = json.loads(files[pkg_path])
                deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
                scripts = pkg.get("scripts") or {}
                if not deps:
                    pkg_detail = f"{pkg_path} declares no dependencies"
                elif stack.get("frontend") == "react-vite" and any(d not in deps for d in ("react", "react-dom", "vite")):
                    missing = [d for d in ("react", "react-dom", "vite") if d not in deps]
                    pkg_detail = f"Missing dependencies: {', '.join(missing)}"
                elif "dev" not in scripts and "start" not in scripts:
                    pkg_detail = "Missing 'dev' or 'start' script"
                else:
                    pkg_ok = True
                    pkg_detail = f"Valid JSON ({len(deps)} dependencies, scripts configured)"
            except json.JSONDecodeError as exc:
                pkg_detail = f"Invalid JSON: {exc.msg}"
            add_check("package_json_valid", pkg_ok, pkg_detail)

        broken_imports: list[str] = []
        for path, content in files.items():
            if Path(path).suffix.lower() in (".js", ".jsx", ".ts", ".tsx"):
                for imp in _REL_IMPORT_RE.findall(content):
                    if not _resolve_relative_import(path, imp, file_set):
                        broken_imports.append(f"{path} -> {imp}")
        add_check(
            "frontend_imports_resolve",
            len(broken_imports) == 0,
            "All relative JS/TS/JSX imports resolve" if not broken_imports else f"Unresolved: {', '.join(broken_imports[:6])}",
        )

    # 3. Safe Python static AST syntax check (zero host code execution!)
    py_files = {p: c for p, c in files.items() if p.endswith(".py")}
    if py_files:
        syntax_errors: list[str] = []
        for path, content in py_files.items():
            try:
                ast.parse(content, filename=path)
            except SyntaxError as exc:
                syntax_errors.append(f"{path}:{exc.lineno} ({exc.msg})")
        add_check(
            "python_syntax_valid",
            len(syntax_errors) == 0,
            f"All {len(py_files)} Python file(s) parsed cleanly with ast.parse"
            if not syntax_errors
            else f"Syntax error(s): {', '.join(syntax_errors[:4])}",
        )
        has_py_deps = any(
            p.endswith(("requirements.txt", "pyproject.toml", "Pipfile")) for p in file_set
        )
        add_check(
            "python_dependencies_declared",
            has_py_deps,
            "requirements.txt / pyproject.toml present" if has_py_deps else "Missing requirements.txt or pyproject.toml",
            required=False,
        )

    # 4. Validate all JSON and XML files (pom.xml, tsconfig.json, etc.)
    bad_configs: list[str] = []
    for path, content in files.items():
        if path == pkg_path:
            continue
        if path.endswith(".json"):
            try:
                json.loads(content)
            except json.JSONDecodeError as exc:
                bad_configs.append(f"{path}: {exc.msg}")
        elif path.endswith(".xml"):
            try:
                ET.fromstring(content)
            except ET.ParseError as exc:
                bad_configs.append(f"{path}: {exc}")
    if bad_configs or any(p.endswith((".json", ".xml")) for p in file_set):
        add_check(
            "config_files_valid",
            len(bad_configs) == 0,
            "All JSON/XML configuration files parsed cleanly" if not bad_configs else f"Invalid config: {', '.join(bad_configs[:4])}",
        )

    # 5. Spring Boot structural check (only when backend is actually Spring Boot)
    if stack.get("backend") == "spring-boot":
        has_pom = any(p.endswith("pom.xml") for p in file_set)
        has_props = any(p.endswith(("application.properties", "application.yml", "application.yaml")) for p in file_set)
        has_ctrl = any(p.endswith(".java") and "@RestController" in c for p, c in files.items())
        has_entity = any(p.endswith(".java") and ("@Entity" in c or "/entity/" in p or "/model/" in p) for p, c in files.items())
        missing_sb = [
            lbl for lbl, ok in [
                ("pom.xml", has_pom),
                ("application.properties/yml", has_props),
                ("@RestController", has_ctrl),
                ("entity/model", has_entity),
            ] if not ok
        ]
        add_check(
            "spring_boot_structure",
            len(missing_sb) == 0,
            "Spring Boot project structure verified" if not missing_sb else f"Missing: {', '.join(missing_sb)}",
        )

    # 6. Full-stack CORS & API route sanity
    if stack.get("is_fullstack"):
        backend_all = "\n".join(c for p, c in files.items() if p.startswith("backend/"))
        has_cors = bool(
            re.search(r"cors|CrossOrigin|addCorsMappings|CORSMiddleware", backend_all, re.IGNORECASE)
        )
        add_check(
            "cors_configured",
            has_cors,
            "CORS configuration detected in backend" if has_cors else "No CORS configuration detected",
            required=False,
        )

        # Verify at least one /api/ route declared in backend appears in frontend API calls
        be_routes = set(re.findall(r"""["'](/api/[a-zA-Z0-9_-]+)""", backend_all))
        fe_all = "\n".join(c for p, c in files.items() if p.startswith("frontend/"))
        route_ok = True
        detail = "API endpoints aligned between backend and frontend"
        if be_routes:
            matched = [r for r in be_routes if r in fe_all or r.replace("/api/", "/") in fe_all]
            route_ok = len(matched) > 0
            detail = (
                f"Matched routes: {', '.join(sorted(matched)[:5])}"
                if route_ok
                else f"Backend routes ({', '.join(sorted(be_routes)[:4])}) not referenced in frontend"
            )
        add_check("api_endpoints_match", route_ok, detail, required=bool(be_routes))

    # 7. Placeholder / TODO advisory
    placeholder_hits = [
        path for path, content in files.items()
        if not path.lower().endswith(".md") and any(pat.search(content) for pat in PLACEHOLDER_PATTERNS)
    ]
    add_check(
        "no_placeholders",
        len(placeholder_hits) == 0,
        "No TODO/placeholder stubs detected" if not placeholder_hits else f"Placeholders found in: {', '.join(placeholder_hits[:6])}",
        required=False,
    )

    # 8. Honest external runtime tool availability notes
    tools = {
        "python": bool(shutil.which("python") or shutil.which("python3")),
        "node": bool(shutil.which("node")),
        "npm": bool(shutil.which("npm")),
        "java": bool(shutil.which("java")),
        "mvn": bool(shutil.which("mvn")),
        "go": bool(shutil.which("go")),
        "cargo": bool(shutil.which("cargo")),
    }
    limitations: list[str] = []
    if stack.get("backend") == "spring-boot":
        if not tools["mvn"]:
            limitations.append("Maven (`mvn`) is not installed in this environment, so Spring Boot compilation and JUnit tests were NOT executed.")
        else:
            limitations.append("Generated Maven compilation/tests were not auto-executed for safety; run `mvn clean test` locally in `backend/`.")
    if stack.get("has_frontend") or pkg_path:
        limitations.append("Frontend `npm install && npm run build` was not auto-executed for safety (no arbitrary package install); run locally.")
    if py_files:
        limitations.append("Generated Python files passed static AST syntax verification only; runtime execution and pytest were not auto-executed on the host.")

    core_passed = all(c["passed"] for c in checks if c.get("required", True))
    return {
        "passed": core_passed,
        "checks": checks,
        "issues": issues,
        "limitations": limitations,
        "tools_available": tools,
    }


def render_folder_tree(file_paths: list[str], root_name: str = "project") -> str:
    """Renders an accurate ASCII folder tree derived directly from the packaged file paths."""
    norm_paths = sorted(
        {str(p).replace("\\", "/").strip("/") for p in (file_paths or []) if str(p).strip()}
    )
    if not norm_paths:
        return f"{root_name}/"

    tree: dict[str, Any] = {}
    for p in norm_paths:
        parts = [seg for seg in p.split("/") if seg]
        cur = tree
        for seg in parts[:-1]:
            cur = cur.setdefault(seg, {})
        cur[parts[-1]] = None

    lines = [f"{root_name}/"]

    def _walk(node: dict[str, Any], prefix: str) -> None:
        # Directories first, then files (alphabetical within each group)
        entries = sorted(node.items(), key=lambda kv: (kv[1] is None, kv[0].lower()))
        for idx, (name, child) in enumerate(entries):
            is_last = idx == len(entries) - 1
            connector = "└── " if is_last else "├── "
            if isinstance(child, dict):
                lines.append(f"{prefix}{connector}{name}/")
                _walk(child, prefix + ("    " if is_last else "│   "))
            else:
                lines.append(f"{prefix}{connector}{name}")

    _walk(tree, "")
    return "\n".join(lines)


def _extract_top_level_object_keys(body_text: str) -> set[str]:
    """Extracts top-level keys of a JS/Mongoose object literal without leaking nested option keys."""
    keys: set[str] = set()
    depth = 0
    in_str: Optional[str] = None
    i = 0
    n = len(body_text)
    at_start = True
    while i < n:
        ch = body_text[i]
        if in_str:
            if ch == "\\":
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch == "/" and i + 1 < n and body_text[i + 1] == "/":
            nl = body_text.find("\n", i)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and i + 1 < n and body_text[i + 1] == "*":
            end_c = body_text.find("*/", i + 2)
            i = n if end_c == -1 else end_c + 2
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            at_start = False
            i += 1
            continue
        if ch in ("{", "(", "["):
            depth += 1
            at_start = False
            i += 1
            continue
        if ch in ("}", ")", "]"):
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0:
            if ch == ",":
                at_start = True
                i += 1
                continue
            if ch.isspace():
                i += 1
                continue
            if at_start:
                mk = re.match(r"['\"]?([A-Za-z_]\w*)['\"]?\s*:", body_text[i:])
                if mk:
                    keys.add(mk.group(1))
                    at_start = False
                    i += mk.end()
                    continue
                at_start = False
        i += 1
    return keys


def _slice_balanced_braces(text: str, open_brace_end: int, limit: int = 8000) -> str:
    """Slices content inside `{ ... }` starting immediately after `{`."""
    depth = 1
    idx = open_brace_end
    stop = min(len(text), open_brace_end + limit)
    in_s: Optional[str] = None
    while idx < stop and depth > 0:
        ch = text[idx]
        if in_s:
            if ch == "\\":
                idx += 2
                continue
            if ch == in_s:
                in_s = None
            idx += 1
            continue
        if ch in ("'", '"', "`"):
            in_s = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        idx += 1
    return text[open_brace_end : idx - 1] if depth == 0 else ""


def _extract_backend_entity_fields(backend_files: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Extracts {entity_key: {'file': path, 'fields': set[str], 'relations': set[str]}} from Java/Python/JS/Prisma models."""
    entities: dict[str, dict[str, Any]] = {}
    for p, content in backend_files.items():
        text = content or ""
        if p.endswith(".java") and (
            "@Entity" in text or "/model/" in f"/{p.lower()}" or "/entity/" in f"/{p.lower()}"
        ):
            cls_m = re.search(r"\b(?:public\s+)?class\s+([A-Za-z_]\w*)", text)
            if not cls_m:
                continue
            key = cls_m.group(1).lower()
            fields: set[str] = set()
            relations: set[str] = set()
            for f_match in re.finditer(
                r"(?:(@(?:ManyToOne|OneToOne|OneToMany|ManyToMany)[^\n]*\n(?:\s*@\w+[^\n]*\n)*)\s*)?"
                r"private\s+(?:final\s+)?([A-Za-z0-9_<>,\[\]]+)\s+([a-zA-Z_]\w*)\s*(?:=|;)",
                text,
            ):
                ann = f_match.group(1) or ""
                fname = f_match.group(3)
                fields.add(fname)
                if ann:
                    relations.add(fname)
            if fields:
                entities[key] = {"file": p, "fields": fields, "relations": relations}
        elif p.endswith(".py") and (
            "/models/" in f"/{p.lower()}" or "/schemas/" in f"/{p.lower()}" or Path(p).name.lower() in ("models.py", "schemas.py")
        ):
            try:
                tree = ast.parse(text, filename=p)
            except SyntaxError:
                continue
            for node in tree.body:
                if not isinstance(node, ast.ClassDef):
                    continue
                key = node.name.lower()
                fields = set()
                for stmt in node.body:
                    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                        fields.add(stmt.target.id)
                    elif isinstance(stmt, ast.Assign):
                        for tgt in stmt.targets:
                            if isinstance(tgt, ast.Name) and not tgt.id.startswith("_"):
                                fields.add(tgt.id)
                if fields and key not in entities:
                    entities[key] = {"file": p, "fields": fields, "relations": set()}
        elif p.endswith((".js", ".ts", ".mjs", ".cjs")) and re.search(
            r"\bnew\s+(?:mongoose\.)?Schema\s*\(\s*\{", text
        ):
            sm = re.search(r"\bnew\s+(?:mongoose\.)?Schema\s*\(\s*\{", text)
            if not sm:
                continue
            body = _slice_balanced_braces(text, sm.end())
            if not body:
                continue
            after = text[sm.end() + len(body) : sm.end() + len(body) + 200]
            if re.search(r"\bstrict\s*:\s*false\b", after):
                continue
            fields = _extract_top_level_object_keys(body)
            fields.update({"_id", "id"})
            if re.search(r"\btimestamps\s*:\s*true\b", after):
                fields.update({"createdAt", "updatedAt"})
            mm = re.search(r"""\bmongoose\.model\s*\(\s*["']([A-Za-z_]\w*)["']""", text)
            raw_name = mm.group(1) if mm else re.sub(r"(?:Model|Schema)$", "", Path(p).stem, flags=re.I)
            key = raw_name.strip().lower()
            if key and fields and key not in entities:
                entities[key] = {"file": p, "fields": fields, "relations": set()}
        elif p.endswith(".prisma"):
            for pm in re.finditer(r"\bmodel\s+([A-Za-z_]\w*)\s*\{", text):
                body = _slice_balanced_braces(text, pm.end())
                fields = set()
                for ln in body.splitlines():
                    s = ln.split("//", 1)[0].strip()
                    if not s or s.startswith("@@"):
                        continue
                    parts = s.split()
                    if len(parts) >= 2 and re.match(r"^[A-Za-z_]\w*$", parts[0]):
                        fields.add(parts[0])
                key = pm.group(1).lower()
                if fields and key not in entities:
                    entities[key] = {"file": p, "fields": fields, "relations": set()}
    return entities


def _resolve_frontend_rel_module(source_path: str, spec: str, all_files: set[str]) -> Optional[str]:
    return resolve_relative_js_module(
        source_path,
        spec,
        all_files,
        extensions=(".js", ".jsx", ".ts", ".tsx"),
        index_extensions=(".js", ".jsx"),
    )


def _detect_axios_double_prefix(
    frontend_files: dict[str, str],
) -> tuple[list[dict[str, str]], dict[str, str], dict[str, set[str]]]:
    """Detects Axios instances with /api baseURL called with '/api/...' (producing /api/api/...).

    Returns ``(double_prefix_calls, axios_base_by_file, raw_response_fns_by_file)``.
    """
    fe_set = set(frontend_files.keys())
    axios_base_by_file: dict[str, str] = {}
    axios_var_by_file: dict[str, str] = {}
    raw_response_fns_by_file: dict[str, set[str]] = {}

    for p, content in frontend_files.items():
        if Path(p).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx", ".mjs"):
            continue
        m = re.search(
            r"""(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*axios\.create\(\s*\{[\s\S]{0,240}?baseURL\s*:\s*[`"'](?:https?://[^/"']+)?(/api(?:/[a-zA-Z0-9_-]+)*)/?[`"']""",
            content,
        )
        if m:
            var_name, base_path = m.group(1), m.group(2).rstrip("/")
            axios_var_by_file[p] = var_name
            axios_base_by_file[p] = base_path
            # Detect exported helper functions returning raw AxiosResponse (no .then(...data))
            raw_fns: set[str] = set()
            for fn_name, expr in re.findall(
                r"""\bexport\s+const\s+([A-Za-z_$][\w$]*)\s*=\s*\([^)]*\)\s*=>\s*([^;\n]+)""",
                content,
            ):
                if re.search(rf"\b{re.escape(var_name)}\.(?:get|post|put|delete|patch)\s*\(", expr) and ".data" not in expr:
                    raw_fns.add(fn_name)
            if raw_fns:
                raw_response_fns_by_file[p] = raw_fns

    double_prefix_calls: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for p, content in sorted(frontend_files.items()):
        if Path(p).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte"):
            continue
        client_vars: list[tuple[str, str]] = []
        if p in axios_var_by_file:
            client_vars.append((axios_var_by_file[p], axios_base_by_file[p]))
        for imp_var, rel_spec in re.findall(
            r"""\bimport\s+([A-Za-z_$][\w$]*)\s*(?:,\s*\{[^}]*\})?\s+from\s+["'](\.[^"']+)["']""",
            content,
        ):
            target = _resolve_frontend_rel_module(p, rel_spec, fe_set)
            if target and target in axios_base_by_file:
                client_vars.append((imp_var, axios_base_by_file[target]))

        for var_name, base_url in client_vars:
            for verb, call_path in re.findall(
                rf"""\b{re.escape(var_name)}\.(get|post|put|delete|patch)\(\s*[`"'](/api(?:/[a-zA-Z0-9_/\-${{}}]+)?)[`"']""",
                content,
                re.IGNORECASE,
            ):
                if base_url.startswith("/api") and call_path.startswith("/api"):
                    resolved = base_url.rstrip("/") + call_path
                    key = (p, resolved)
                    if key not in seen:
                        seen.add(key)
                        double_prefix_calls.append({
                            "file": p,
                            "call": f"{var_name}.{verb.lower()}('{call_path}')",
                            "base_url": base_url,
                            "resolved_path": resolved,
                        })

    return double_prefix_calls, axios_base_by_file, raw_response_fns_by_file


def _detect_field_mismatches(
    frontend_files: dict[str, str],
    entities: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Detects frontend payload keys and JSX/member accesses missing from backend entity models."""
    if not entities:
        return []
    mismatches: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    js_reserved = {
        "map", "filter", "find", "length", "push", "pop", "slice", "join", "includes",
        "toString", "valueOf", "trim", "toLowerCase", "toUpperCase", "data", "status",
        "target", "value", "preventDefault", "then", "catch", "finally",
    }

    for p, content in sorted(frontend_files.items()):
        if Path(p).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx"):
            continue
        text = content or ""
        # 1. State/payload literal keys: useState({ name: '', age: '', ... })
        for state_var, obj_body in re.findall(
            r"""const\s*\[\s*([a-zA-Z_]\w*)\s*,\s*set[A-Z]\w*\s*\]\s*=\s*useState\(\s*\{([^}]{1,400})\}\s*\)""",
            text,
        ):
            ent_key = state_var.lower()
            ent = entities.get(ent_key)
            if not ent:
                continue
            be_fields = ent["fields"]
            for key_name in re.findall(r"""(?:^|[,{\s])([a-zA-Z_]\w*)\s*:""", obj_body):
                if key_name in be_fields:
                    continue
                sig = (p, ent_key, key_name, "payload")
                if sig in seen:
                    continue
                seen.add(sig)
                mismatches.append({
                    "file": p,
                    "backend_file": ent["file"],
                    "entity": ent_key,
                    "field": key_name,
                    "kind": "payload",
                    "expected_fields": sorted(be_fields),
                    "detail": (
                        f"Payload field '{key_name}' on '{state_var}' does not exist in "
                        f"backend entity {ent['file']} (fields: {', '.join(sorted(be_fields))})"
                    ),
                })

        # 2. Direct property accesses on entity-named variables: patient.name, appointment.date
        for ent_key, ent in entities.items():
            be_fields = ent["fields"]
            # Also track one-hop nested accesses like appointment.patient.name
            for m_access in re.finditer(rf"\b{re.escape(ent_key)}\.([a-zA-Z_]\w*)(?:\.([a-zA-Z_]\w*))?", text):
                prop1 = m_access.group(1)
                prop2 = m_access.group(2)
                if prop1 in js_reserved:
                    continue
                if prop1 not in be_fields:
                    sig = (p, ent_key, prop1, "response_access")
                    if sig not in seen:
                        seen.add(sig)
                        mismatches.append({
                            "file": p,
                            "backend_file": ent["file"],
                            "entity": ent_key,
                            "field": prop1,
                            "kind": "response_access",
                            "expected_fields": sorted(be_fields),
                            "detail": (
                                f"Reads '{ent_key}.{prop1}' but backend entity {ent['file']} "
                                f"has fields: {', '.join(sorted(be_fields))}"
                            ),
                        })
                elif prop2 and prop2 not in js_reserved and prop1 in entities:
                    nested_ent = entities[prop1]
                    if prop2 not in nested_ent["fields"]:
                        sig = (p, prop1, prop2, "response_access")
                        if sig not in seen:
                            seen.add(sig)
                            mismatches.append({
                                "file": p,
                                "backend_file": nested_ent["file"],
                                "entity": prop1,
                                "field": prop2,
                                "kind": "response_access",
                                "expected_fields": sorted(nested_ent["fields"]),
                                "detail": (
                                    f"Reads '{ent_key}.{prop1}.{prop2}' but backend entity {nested_ent['file']} "
                                    f"has fields: {', '.join(sorted(nested_ent['fields']))}"
                                ),
                            })

    return mismatches[:20]


def _detect_axios_response_handling_issues(
    frontend_files: dict[str, str],
    raw_response_fns_by_file: dict[str, set[str]],
) -> list[dict[str, str]]:
    """Detects passing raw AxiosResponse directly to state that is later iterated as an array."""
    if not raw_response_fns_by_file:
        return []
    fe_set = set(frontend_files.keys())
    issues: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for p, content in sorted(frontend_files.items()):
        if Path(p).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx"):
            continue
        text = content or ""
        imported_raw: set[str] = set()
        for raw_names, rel_spec in re.findall(
            r"""\bimport\s+\{([^}]+)\}\s+from\s+["'](\.[^"']+)["']""",
            text,
        ):
            target = _resolve_frontend_rel_module(p, rel_spec, fe_set)
            if not target or target not in raw_response_fns_by_file:
                continue
            target_raw = raw_response_fns_by_file[target]
            for nm in raw_names.split(","):
                orig = re.split(r"\s+as\s+", nm.strip(), maxsplit=1)[0].strip()
                if orig in target_raw:
                    imported_raw.add(orig)
        if not imported_raw:
            continue

        for fn_name in sorted(imported_raw):
            # Case A: const data = await getPatients(); setPatients(data); ... patients.map(
            for var_name in re.findall(rf"""(?:const|let)\s+([a-zA-Z_]\w*)\s*=\s*await\s+{re.escape(fn_name)}\s*\(""", text):
                if re.search(rf"""\b{re.escape(var_name)}\.data\b""", text):
                    continue
                if re.search(rf"""\b{re.escape(var_name)}\.(?:map|filter|forEach|reduce)\s*\(""", text):
                    key = (p, fn_name)
                    if key not in seen:
                        seen.add(key)
                        issues.append({
                            "file": p,
                            "function": fn_name,
                            "detail": f"'{fn_name}()' returns an AxiosResponse, not an array; use '{var_name}.data' before calling array methods.",
                        })
                    continue
                for setter_name in re.findall(rf"""\b(set[A-Z]\w*)\(\s*{re.escape(var_name)}\s*\)""", text):
                    state_m = re.search(rf"""const\s*\[\s*([a-zA-Z_]\w*)\s*,\s*{re.escape(setter_name)}\s*\]\s*=\s*useState""", text)
                    if state_m:
                        state_var = state_m.group(1)
                        if re.search(rf"""\b{re.escape(state_var)}\.(?:map|filter|forEach|reduce)\s*\(""", text):
                            key = (p, fn_name)
                            if key not in seen:
                                seen.add(key)
                                issues.append({
                                    "file": p,
                                    "function": fn_name,
                                    "detail": (
                                        f"'{fn_name}()' returns an AxiosResponse, passed directly into '{setter_name}({var_name})' "
                                        f"and iterated via '{state_var}.map(...)'; use '{var_name}.data'."
                                    ),
                                })
    return issues


def check_frontend_backend_contract(files: dict[str, str], stack: dict[str, Any]) -> dict[str, Any]:
    """Statically checks API route compatibility, HTTP methods, Express router mount prefixes,
    Axios baseURL double-prefixing, request/response entity field drift, and raw AxiosResponse misuse.
    """
    if not stack.get("is_fullstack"):
        return {
            "applicable": False,
            "passed": True,
            "matched": [],
            "unmatched_frontend_calls": [],
            "backend_routes": [],
            "backend_route_methods": {},
            "double_prefix_calls": [],
            "method_mismatches": [],
            "field_mismatches": [],
            "response_handling_issues": [],
            "affected_files": [],
        }

    backend_files = {p: c for p, c in files.items() if p.startswith("backend/")}
    frontend_files = {p: c for p, c in files.items() if p.startswith("frontend/")}
    if not backend_files or not frontend_files:
        return {
            "applicable": False,
            "passed": True,
            "matched": [],
            "unmatched_frontend_calls": [],
            "backend_routes": [],
            "backend_route_methods": {},
            "double_prefix_calls": [],
            "method_mismatches": [],
            "field_mismatches": [],
            "response_handling_issues": [],
            "affected_files": [],
        }

    def _norm_route(raw: str) -> str:
        r = re.sub(r"\$\{[^}]+\}", "{id}", raw)
        r = re.sub(r"\{[^}]+\}", "{id}", r)
        r = re.sub(r"<[^>]+>", "{id}", r)
        r = re.sub(r":[A-Za-z_]\w*", "{id}", r)
        return r.split("?", 1)[0].rstrip("/")

    be_routes: set[str] = set()
    be_route_methods: dict[str, set[str]] = {}
    express_mounts = _extract_express_mount_prefixes(backend_files)

    def _add_be_route(raw_path: str, verb: str) -> None:
        nr = _norm_route(raw_path)
        if not nr.startswith("/api"):
            return
        be_routes.add(nr)
        be_route_methods.setdefault(nr, set()).add(verb.upper())

    for p, content in backend_files.items():
        if p.endswith(".py"):
            pfx_m = re.search(r'APIRouter\(\s*[^)]*prefix\s*=\s*["\']([^"\']+)["\']', content)
            pfx = pfx_m.group(1).rstrip("/") if pfx_m else ""
            for verb, rpath in re.findall(r'@\w+\.(get|post|put|delete|patch)\(\s*["\']([^"\']*)["\']', content, re.I):
                full = (pfx + ("/" + rpath.lstrip("/") if rpath else "")) or "/"
                _add_be_route(full, verb)
            for rpath in re.findall(r'path\(\s*["\'](api/[^"\']+)["\']', content):
                _add_be_route("/" + rpath, "*")
        elif p.endswith(".java"):
            base_m = re.search(r'@RequestMapping\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']', content)
            base_p = base_m.group(1).rstrip("/") if base_m else ""
            for verb, rpath in re.findall(r'@(Get|Post|Put|Delete|Patch)Mapping(?:\(\s*(?:value\s*=\s*)?["\']([^"\']*)["\'])?', content):
                full = (base_p + ("/" + rpath.lstrip("/") if rpath else "")) or "/"
                _add_be_route(full, verb)
        elif p.endswith((".js", ".ts", ".mjs", ".cjs")):
            mount_pfx = express_mounts.get(p, "")
            for verb, rpath in re.findall(r'\b(?:app|router)\.(get|post|put|delete|patch)\(\s*["\']([^"\']+)["\']', content, re.I):
                if rpath.startswith("/api"):
                    _add_be_route(rpath, verb)
                elif mount_pfx and mount_pfx.startswith("/api"):
                    full = mount_pfx.rstrip("/") + ("" if rpath in ("", "/") else ("/" + rpath.lstrip("/")))
                    _add_be_route(full, verb)
            nest_ctrl_m = re.search(r'@Controller\(\s*["\']?([^"\')]*)["\']?\s*\)', content)
            if nest_ctrl_m:
                ctrl_base = "/" + nest_ctrl_m.group(1).strip("/")
                for verb, rpath in re.findall(r'@(Get|Post|Put|Delete|Patch)\(\s*(?:["\']([^"\']*)["\'])?\s*\)', content):
                    full = (ctrl_base.rstrip("/") + ("/" + rpath.lstrip("/") if rpath else "")) or "/"
                    _add_be_route(full, verb)
        elif p.endswith(".go"):
            for verb, rpath in re.findall(r'\.(GET|POST|PUT|DELETE|PATCH|Get|Post|Put|Delete|Patch)\(\s*["\'](/api[^"\']*)["\']', content):
                _add_be_route(rpath, verb)
            for rpath in re.findall(r'HandleFunc\(\s*["\'](/api[^"\']*)["\']', content):
                _add_be_route(rpath, "*")
        elif p.endswith(".rs"):
            for rpath in re.findall(r'\.route\(\s*["\'](/api[^"\']*)["\']', content):
                _add_be_route(rpath, "*")
            for verb, rpath in re.findall(r'#\[(get|post|put|delete|patch)\(\s*["\'](/api[^"\']*)["\']', content):
                _add_be_route(rpath, verb)
        elif p.endswith(".cs"):
            ctrl_m = re.search(r'\[Route\(\s*["\']([^"\']+)["\']\s*\)\]', content)
            base_cs = "/" + ctrl_m.group(1).strip("/") if ctrl_m else ""
            for verb, rpath in re.findall(r'\[Http(Get|Post|Put|Delete|Patch)(?:\(\s*["\']([^"\']*)["\']\s*\))?\]', content):
                full = (base_cs.rstrip("/") + ("/" + rpath.lstrip("/") if rpath else "")) or "/"
                _add_be_route(full, verb)
        elif p.endswith(".php"):
            for verb, rpath in re.findall(r'Route::(get|post|put|delete|patch)\(\s*["\']([^"\']+)["\']', content, re.I):
                full = "/api/" + rpath.lstrip("/") if not rpath.startswith("/api") else rpath
                _add_be_route(full, verb)

    double_prefix_calls, axios_base_by_file, raw_response_fns_by_file = _detect_axios_double_prefix(frontend_files)
    entities = _extract_backend_entity_fields(backend_files)
    field_mismatches = _detect_field_mismatches(frontend_files, entities)
    response_handling_issues = _detect_axios_response_handling_issues(frontend_files, raw_response_fns_by_file)

    affected_files: set[str] = set()
    for d in double_prefix_calls:
        affected_files.add(d["file"])
    for f in field_mismatches:
        affected_files.add(f["file"])
        if f.get("backend_file"):
            affected_files.add(f["backend_file"])
    for r in response_handling_issues:
        affected_files.add(r["file"])
    if double_prefix_calls:
        affected_files.update(axios_base_by_file.keys())

    fe_calls: set[str] = set()
    fe_call_methods: list[dict[str, str]] = []
    seen_fe_methods: set[tuple[str, str, str]] = set()

    def _add_fe_method(fp: str, verb: str, norm_path: str) -> None:
        v = verb.upper()
        sig = (fp, v, norm_path)
        if sig not in seen_fe_methods and norm_path.startswith("/api"):
            seen_fe_methods.add(sig)
            fe_call_methods.append({"file": fp, "method": v, "path": norm_path})

    for p, content in frontend_files.items():
        if Path(p).suffix.lower() not in (".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte"):
            continue
        for raw in re.findall(r"""[`"'](/api/[a-zA-Z0-9_/\-${}]+)[`"']""", content):
            fe_calls.add(_norm_route(raw))
        # Resolve Axios baseURL: '/api...' or API_BASE = '.../api...' + relative calls
        base_m = re.search(
            r"""(?:baseURL\s*:\s*|const\s+[A-Z0-9_]*API[A-Z0-9_]*\s*=\s*)[`"'](?:https?://[^/"']+)?(/api(?:/[a-zA-Z0-9_-]+)*)[`"']""",
            content,
        )
        base_url = base_m.group(1).rstrip("/") if base_m else ""
        if base_url:
            for verb, rel in re.findall(
                r"""\b(?:api|client|axios|http)\.(get|post|put|delete|patch)\(\s*[`"'](/[a-zA-Z0-9_/\-${}]*)[`"']""",
                content,
                re.I,
            ):
                if not rel.startswith("/api"):
                    norm_p = _norm_route(base_url + rel)
                    fe_calls.add(norm_p)
                    _add_fe_method(p, verb, norm_p)
            for rel, opts in re.findall(
                r"""\bfetch\(\s*`\$\{[A-Z0-9_]*API[A-Z0-9_]*\}(/[a-zA-Z0-9_/\-${}]*)`(?:\s*,\s*\{([^}]{0,240})\})?\s*\)""",
                content,
            ):
                norm_p = _norm_route(base_url + rel)
                fe_calls.add(norm_p)
                if opts:
                    mm = re.search(r"""\bmethod\s*:\s*["']([A-Za-z]+)["']""", opts)
                    if mm:
                        _add_fe_method(p, mm.group(1), norm_p)
                else:
                    _add_fe_method(p, "GET", norm_p)
        # Direct fetch/axios calls with `${API_BASE}/api/...` (with or without base_url or query string)
        for rel, opts in re.findall(
            r"""\bfetch\(\s*`\$\{[A-Za-z0-9_]*API[A-Za-z0-9_]*\}(/api(?:/[a-zA-Z0-9_/\-${}]*)?)(?:\?[^`]*)?`(?:\s*,\s*\{([^}]{0,240})\})?\s*\)""",
            content,
        ):
            norm_p = _norm_route(rel)
            fe_calls.add(norm_p)
            if opts:
                mm = re.search(r"""\bmethod\s*:\s*["']([A-Za-z]+)["']""", opts)
                if mm:
                    _add_fe_method(p, mm.group(1), norm_p)
            else:
                _add_fe_method(p, "GET", norm_p)
        for verb, rel in re.findall(
            r"""\b(?:api|client|axios|http)\.(get|post|put|delete|patch)\(\s*`\$\{[A-Za-z0-9_]*API[A-Za-z0-9_]*\}(/api(?:/[a-zA-Z0-9_/\-${}]*)?)(?:\?[^`]*)?`""",
            content,
            re.I,
        ):
            norm_p = _norm_route(rel)
            fe_calls.add(norm_p)
            _add_fe_method(p, verb, norm_p)
        # Direct absolute /api/... calls via axios/http client or fetch
        for verb, abs_p in re.findall(
            r"""\b(?:api|client|axios|http)\.(get|post|put|delete|patch)\(\s*[`"'](/api(?:/[a-zA-Z0-9_/\-${}]+)?)(?:\?[^`"']*)?[`"']""",
            content,
            re.I,
        ):
            norm_p = _norm_route(abs_p)
            fe_calls.add(norm_p)
            _add_fe_method(p, verb, norm_p)
        for abs_p, opts in re.findall(
            r"""\bfetch\(\s*[`"'](/api/[a-zA-Z0-9_/\-${}]+)(?:\?[^`"']*)?[`"'](?:\s*,\s*\{([^}]{0,240})\})?\s*\)""",
            content,
        ):
            norm_p = _norm_route(abs_p)
            fe_calls.add(norm_p)
            if opts:
                mm = re.search(r"""\bmethod\s*:\s*["']([A-Za-z]+)["']""", opts)
                if mm:
                    _add_fe_method(p, mm.group(1), norm_p)
            else:
                _add_fe_method(p, "GET", norm_p)

    # Add resolved double-prefix paths (e.g., /api/api/appointments) so they fail route matching
    for d in double_prefix_calls:
        fe_calls.add(_norm_route(d["resolved_path"]))

    # Validate HTTP methods only on exact normalized path matches (avoid collection vs item false positives)
    method_mismatches: list[dict[str, Any]] = []
    seen_mm: set[tuple[str, str, str]] = set()
    for call in fe_call_methods:
        c_path = call["path"]
        c_verb = call["method"]
        if c_path.startswith("/api/api/"):
            continue
        allowed = be_route_methods.get(c_path)
        if not allowed or "*" in allowed or c_verb in allowed:
            continue
        sig = (call["file"], c_verb, c_path)
        if sig not in seen_mm:
            seen_mm.add(sig)
            affected_files.add(call["file"])
            method_mismatches.append({
                "file": call["file"],
                "method": c_verb,
                "path": c_path,
                "allowed_methods": sorted(allowed),
                "detail": (
                    f"{c_verb} {c_path} is not allowed by backend route "
                    f"(supports: {', '.join(sorted(allowed))})"
                ),
            })

    has_semantic_defects = bool(
        double_prefix_calls or method_mismatches or field_mismatches or response_handling_issues
    )

    if (not be_routes or not fe_calls) and not has_semantic_defects:
        if be_routes and not fe_calls:
            return {
                "applicable": True,
                "passed": False,
                "skipped": False,
                "matched": [],
                "unmatched_frontend_calls": [],
                "backend_routes": sorted(be_routes),
                "backend_route_methods": {k: sorted(v) for k, v in sorted(be_route_methods.items())},
                "double_prefix_calls": [],
                "method_mismatches": [],
                "field_mismatches": [],
                "response_handling_issues": [],
                "affected_files": [],
                "warning": "Backend defines API routes, but no frontend API calls were detected (api.js may be boilerplate/disconnected).",
            }
        return {
            "applicable": True,
            "passed": True,
            "skipped": True,
            "matched": [],
            "unmatched_frontend_calls": [],
            "backend_routes": sorted(be_routes),
            "backend_route_methods": {k: sorted(v) for k, v in sorted(be_route_methods.items())},
            "double_prefix_calls": [],
            "method_mismatches": [],
            "field_mismatches": [],
            "response_handling_issues": [],
            "affected_files": [],
        }

    def _matches(call: str, route: str) -> bool:
        if call.startswith("/api/api/"):
            return False
        if call == route:
            return True
        call_base = call.split("/{id}", 1)[0]
        route_base = route.split("/{id}", 1)[0]
        return bool(call_base and route_base and (call_base == route_base or route.startswith(call_base + "/") or call.startswith(route_base + "/")))

    matched = sorted(c for c in fe_calls if any(_matches(c, r) for r in be_routes))
    unmatched = sorted(c for c in fe_calls if c not in matched)
    overall_ok = (len(unmatched) == 0) and not has_semantic_defects
    return {
        "applicable": True,
        "passed": overall_ok,
        "skipped": False,
        "matched": matched,
        "unmatched_frontend_calls": unmatched,
        "backend_routes": sorted(be_routes),
        "backend_route_methods": {k: sorted(v) for k, v in sorted(be_route_methods.items())},
        "double_prefix_calls": double_prefix_calls,
        "method_mismatches": method_mismatches,
        "field_mismatches": field_mismatches,
        "response_handling_issues": response_handling_issues,
        "affected_files": sorted(affected_files),
    }


def resolve_honest_completion_status(
    verification_result: Optional[dict[str, Any]],
    *,
    has_bundle: bool = True,
) -> dict[str, Any]:
    """Single source of truth mapping verification outcomes to honest task & artifact statuses.

    Rules:
    - Only FULLY_VERIFIED (with no completion_blockers) may produce status='completed'.
    - BUILD_VERIFIED, UNCOMPILED, and PARTIALLY_VERIFIED produce status='completed_unverified'.
    - NEEDS_REVIEW produces status='needs_review'.
    - FAILED produces status='failed'.
    """
    ver = verification_result or {}
    v_st = ver.get("verification_status")
    overall = ver.get("overall_status")
    blockers = list(ver.get("completion_blockers") or [])
    is_fully_ver = bool(
        overall == "FULLY VERIFIED"
        and (v_st in (None, "FULLY_VERIFIED"))
        and not blockers
    )
    if has_bundle and not is_fully_ver:
        if v_st == "NEEDS_REVIEW":
            status = "needs_review"
        elif v_st == "FAILED":
            status = "failed"
        elif v_st in ("BUILD_VERIFIED", "UNCOMPILED", "PARTIALLY_VERIFIED"):
            status = "completed_unverified"
        elif blockers:
            status = "needs_review"
        else:
            status = "completed_unverified"
    else:
        status = "completed"

    if status == "completed_unverified":
        if v_st == "BUILD_VERIFIED":
            incomplete_reason: Optional[str] = (
                "Verification status is BUILD_VERIFIED; build/tests passed but runtime verification was not completed."
            )
        else:
            incomplete_reason = (
                f"Verification status is {v_st or overall or 'UNVERIFIED'}; build/tests/runtime were not fully executed."
            )
    elif status in ("needs_review", "failed"):
        incomplete_reason = (
            f"Verification status is {v_st or overall or 'FAILED'}; review unresolved checks."
        )
    else:
        incomplete_reason = None

    return {
        "status": status,
        "completion_status": status,
        "verification_status": v_st or overall,
        "verification_level": overall,
        "fully_verified": is_fully_ver,
        "incomplete_reason": incomplete_reason,
    }


def save_project_bundle(
    db: Session,
    *,
    user_id: str,
    project_slug: str,
    files: dict[str, str],
    verification: dict[str, Any],
) -> tuple[FileRecord, dict[str, Any]]:
    """Writes all validated project files to an isolated workspace directory and creates
    a downloadable ZIP archive tracked in FileRecord.
    """
    if not files:
        raise ValidationError("No valid project files were generated to save.")

    safe_slug = re.sub(r"[^A-Za-z0-9_-]", "-", project_slug or "generated-project").strip("-") or "generated-project"
    settings = get_settings()
    user_root = (settings.storage_path / user_id).resolve()
    bundle_dir = (user_root / "projects" / uuid.uuid4().hex).resolve()
    try:
        bundle_dir.relative_to(user_root)
    except ValueError:
        raise ValidationError("Invalid project storage scope.")
    bundle_dir.mkdir(parents=True, exist_ok=True)

    zip_buf = io.BytesIO()
    saved_paths: list[str] = []
    with zipfile.ZipFile(zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_raw in sorted(files.keys()):
            rel = sanitize_relative_project_path(rel_raw)
            content_bytes = files[rel].encode("utf-8")
            dest = (bundle_dir / rel).resolve()
            try:
                dest.relative_to(bundle_dir)
            except ValueError:
                raise ValidationError(f"Blocked unsafe file path: {rel}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content_bytes)
            zf.writestr(f"{safe_slug}/{rel}", content_bytes)
            saved_paths.append(rel)

    zip_bytes = zip_buf.getvalue()
    stored_zip = save_user_file(user_id, ".zip", zip_bytes)
    zip_path = resolve_user_storage_path(user_id, stored_zip)
    if not zip_path.exists() or zip_path.stat().st_size == 0:
        raise ValidationError("Failed to save generated project archive.")

    zip_name = f"{safe_slug}.zip"
    record = FileRecord(
        user_id=user_id,
        original_name=zip_name,
        stored_name=stored_zip,
        mime_type="application/zip",
        size_bytes=len(zip_bytes),
        category="generated",
        extracted_text="\n".join(saved_paths[:120]),
    )
    db.add(record)
    db.commit()
    db.refresh(record)

    download_url = f"/api/v1/files/{record.id}/download"
    honest = resolve_honest_completion_status(verification, has_bundle=True)
    artifact = {
        "type": "project_bundle",
        "status": honest["status"],
        "verification_status": honest["verification_status"] or "UNVERIFIED",
        "filename": zip_name,
        "name": zip_name,
        "file_id": record.id,
        "url": download_url,
        "download_url": download_url,
        "mime_type": "application/zip",
        "size_bytes": len(zip_bytes),
        "file_count": len(saved_paths),
        "files": saved_paths,
        "verification": verification,
    }
    return record, artifact

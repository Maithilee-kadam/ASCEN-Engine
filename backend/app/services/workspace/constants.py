import re

MAX_WORKSPACE_FILES = 400
MAX_SINGLE_FILE_BYTES = 1 * 1024 * 1024  # 1 MB per text source file
MAX_TOTAL_WORKSPACE_BYTES = 15 * 1024 * 1024  # 15 MB total text workspace

LARGE_DIFF_LINES_THRESHOLD = 2000
LARGE_DIFF_BYTES_THRESHOLD = 150_000

EXCLUDED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
    ".nuxt",
    ".turbo",
    "dist",
    "build",
    "target",
    "out",
    "coverage",
    ".cache",
    ".gradle",
    ".idea",
    ".vscode",
    "bin",
    "obj",
}

BLOCKED_EXTENSIONS = {
    ".exe", ".dll", ".so", ".dylib", ".bin", ".msi", ".bat", ".cmd",
    ".ps1", ".com", ".scr", ".vbs", ".p12", ".pfx", ".pem", ".key",
    ".jks", ".keystore", ".kdbx", ".db", ".sqlite", ".sqlite3",
    ".zip", ".tar", ".gz", ".7z", ".rar", ".jar", ".war", ".class",
    ".pyc", ".pyo", ".pyd", ".whl", ".iso", ".dmg",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".mp3", ".mp4",
    ".wav", ".avi", ".mov", ".pdf", ".woff", ".woff2", ".ttf", ".eot",
}

ALLOWED_TEXT_EXTENSIONS = {
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx",
    ".java", ".kt", ".kts", ".go", ".rs", ".rb", ".php", ".c", ".h",
    ".cpp", ".cc", ".hpp", ".cs", ".sql", ".html", ".htm", ".css",
    ".scss", ".sass", ".less", ".svg", ".json", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".conf", ".xml", ".md", ".txt", ".csv",
    ".sh", ".gradle", ".properties", ".gitignore", ".dockerignore",
    ".env.example", ".editorconfig", ".eslintrc", ".prettierrc",
}

ALLOWED_EXTENSIONLESS = {
    "dockerfile", "makefile", "procfile", "gemfile", "rakefile",
    "license", "readme", "changelog", "gradlew", "cmakelists.txt",
    ".gitkeep",
}

SECRET_FILE_RE = re.compile(
    r"(^|/)\.env($|\.(?!example$|sample$|template$).+)|"
    r"credentials\.json$|secrets?\.(json|ya?ml|toml|txt|py)$|"
    r"id_(rsa|ed25519|ecdsa|dsa)$|"
    r"service[-_]?account.*\.json$",
    re.IGNORECASE,
)

# Secret redaction rules for both upload warning and outgoing AI context
_SECRET_VALUE_PATTERNS = [
    re.compile(r"sk-or-v1-[A-Za-z0-9\-_]{16,}"),
    re.compile(r"\bsk-[A-Za-z0-9\-_]{20,}\b"),
    re.compile(r"AIza[A-Za-z0-9\-_]{20,}"),
    re.compile(r"AQ\.[A-Za-z0-9\-_]{16,}"),
    re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bco-[A-Za-z0-9\-_]{16,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    re.compile(r"\beyJ[A-Za-z0-9\-_]{10,}\.[A-Za-z0-9\-_]{10,}\.[A-Za-z0-9\-_]{10,}\b"),
]

EXT_LANGUAGE_MAP = {
    ".py": "python", ".pyi": "python",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".tsx": "typescript",
    ".java": "java", ".kt": "kotlin", ".kts": "kotlin",
    ".go": "go", ".rs": "rust", ".rb": "ruby", ".php": "php",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".hpp": "cpp",
    ".cs": "csharp", ".sql": "sql",
    ".html": "xml", ".htm": "xml", ".xml": "xml", ".svg": "xml",
    ".css": "css", ".scss": "scss", ".sass": "scss", ".less": "less",
    ".json": "json", ".yaml": "yaml", ".yml": "yaml",
    ".toml": "ini", ".ini": "ini", ".cfg": "ini", ".properties": "properties",
    ".md": "markdown", ".txt": "plaintext", ".csv": "plaintext", ".sh": "bash",
}

ENTRY_POINT_NAMES = {
    "main.py", "app.py", "server.py", "manage.py", "wsgi.py", "asgi.py",
    "index.js", "server.js", "app.js", "main.js", "main.jsx", "app.jsx",
    "index.ts", "server.ts", "main.ts", "main.tsx", "app.tsx",
    "index.html", "application.java", "main.go", "main.rs",
}

CONFIG_NAMES = {
    "package.json", "requirements.txt", "pyproject.toml", "pipfile",
    "pom.xml", "build.gradle", "build.gradle.kts", "go.mod", "cargo.toml",
    "composer.json", "tsconfig.json", "vite.config.js", "vite.config.ts",
    "dockerfile", "docker-compose.yml", "docker-compose.yaml",
    "application.properties", "application.yml", "application.yaml",
    ".env.example", "readme.md",
}

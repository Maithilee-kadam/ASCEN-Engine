"""Universal pinned Docker runtime registry for ASCEN Engine.

Single source of truth for supported runtimes, pinned allowlisted container
images, safe non-root cache environment variables, and honest support status.

Security invariant:
- Only explicitly pinned images in RUNTIME_REGISTRY may ever be run or pulled.
- Arbitrary images referenced by untrusted uploaded project files are rejected.
"""

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass(frozen=True)
class RuntimeSpec:
    id: str
    label: str
    image: Optional[str]
    support_status: str  # tested | implemented | partially_supported | unsupported
    languages: tuple[str, ...] = ()
    package_managers: tuple[str, ...] = ()
    shell: tuple[str, ...] = ("sh", "-c")
    cache_env: dict[str, str] = field(default_factory=dict)
    default_tmpfs_size: str = "64m"
    default_memory_limit: str = "512m"
    default_cpu_limit: str = "1.0"
    default_pids_limit: int = 64
    cache_mount_path: Optional[str] = None
    prepare_command: Optional[str] = None
    notes: str = ""

    def to_dict(self, local_images: Optional[set[str]] = None) -> dict[str, Any]:
        if not self.image:
            image_status = "no_pinned_image"
        elif local_images is None:
            image_status = "unknown"
        else:
            image_status = "present" if self.image in local_images else "missing"
        return {
            "id": self.id,
            "label": self.label,
            "image": self.image,
            "support_status": self.support_status,
            "image_status": image_status,
            "pullable": bool(self.image),
            "languages": list(self.languages),
            "package_managers": list(self.package_managers),
            "default_tmpfs_size": self.default_tmpfs_size,
            "default_memory_limit": self.default_memory_limit,
            "default_cpu_limit": self.default_cpu_limit,
            "default_pids_limit": self.default_pids_limit,
            "notes": self.notes,
        }


RUNTIME_REGISTRY: dict[str, RuntimeSpec] = {
    "python": RuntimeSpec(
        id="python",
        label="Python 3.12",
        image="python:3.12-slim",
        support_status="tested",
        languages=("python",),
        package_managers=("pip", "poetry", "uv"),
        cache_env={
            "PIP_CACHE_DIR": "/tmp/.pip",
            "PYTHONUSERBASE": "/tmp/.pip/user",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
        },
        default_tmpfs_size="128m",
        cache_mount_path="/tmp/.pip",
    ),
    "node": RuntimeSpec(
        id="node",
        label="Node.js 20",
        image="node:20-alpine",
        support_status="tested",
        languages=("javascript", "typescript"),
        package_managers=("npm", "pnpm", "yarn", "bun"),
        cache_env={
            "npm_config_cache": "/tmp/.npm",
            "NPM_CONFIG_UPDATE_NOTIFIER": "false",
            "CHOKIDAR_USEPOLLING": "true",
            "WATCHPACK_POLLING": "true",
            "GOMAXPROCS": "2",
        },
        default_tmpfs_size="256m",
        default_memory_limit="1024m",
        default_pids_limit=256,
        cache_mount_path="/tmp/.npm",
    ),
    "javascript": RuntimeSpec(
        id="javascript",
        label="JavaScript (Node 20)",
        image="node:20-alpine",
        support_status="tested",
        languages=("javascript",),
        package_managers=("npm", "pnpm", "yarn"),
        cache_env={
            "npm_config_cache": "/tmp/.npm",
            "NPM_CONFIG_UPDATE_NOTIFIER": "false",
            "CHOKIDAR_USEPOLLING": "true",
            "WATCHPACK_POLLING": "true",
            "GOMAXPROCS": "2",
        },
        default_tmpfs_size="128m",
        default_memory_limit="1024m",
        default_pids_limit=256,
        cache_mount_path="/tmp/.npm",
    ),
    "typescript": RuntimeSpec(
        id="typescript",
        label="TypeScript (Node 22)",
        image="node:22-alpine",
        support_status="implemented",
        languages=("typescript",),
        package_managers=("npm", "pnpm", "yarn"),
        cache_env={
            "npm_config_cache": "/tmp/.npm",
            "NPM_CONFIG_UPDATE_NOTIFIER": "false",
            "CHOKIDAR_USEPOLLING": "true",
            "WATCHPACK_POLLING": "true",
            "GOMAXPROCS": "2",
        },
        default_tmpfs_size="128m",
        default_memory_limit="1024m",
        default_pids_limit=256,
        cache_mount_path="/tmp/.npm",
        notes="Uses Node 22 native TypeScript stripping (--experimental-strip-types); requires node:22-alpine image.",
    ),
    "java": RuntimeSpec(
        id="java",
        label="Java 17 (Maven)",
        image="maven:3.9-eclipse-temurin-17",
        support_status="tested",
        languages=("java",),
        package_managers=("maven",),
        cache_env={
            "MAVEN_CONFIG": "/tmp/.m2",
            "MAVEN_OPTS": "-Duser.home=/tmp -Dmaven.repo.local=/tmp/.m2/repository",
            "JAVA_TOOL_OPTIONS": "-Dorg.sqlite.tmpdir=/tmp/.m2/sqlite-tmp",
        },
        default_tmpfs_size="256m",
        default_memory_limit="768m",
        default_pids_limit=96,
        cache_mount_path="/tmp/.m2",
        prepare_command="mvn -B -DskipTests package",
        notes=(
            "Uses /tmp/.m2 for non-root read-only rootfs compatibility; "
            "org.sqlite.tmpdir points to /tmp/.m2/sqlite-tmp so sqlite-jdbc native libs load while /tmp stays noexec; "
            "jansi native warning is harmless under tmpfs noexec."
        ),
    ),
    "gradle": RuntimeSpec(
        id="gradle",
        label="Java 17 (Gradle)",
        image="gradle:8-jdk17",
        support_status="implemented",
        languages=("java", "kotlin"),
        package_managers=("gradle",),
        cache_env={
            "GRADLE_USER_HOME": "/tmp/.gradle",
            "JAVA_TOOL_OPTIONS": "-Dorg.sqlite.tmpdir=/tmp/.gradle/sqlite-tmp",
        },
        default_tmpfs_size="256m",
        default_memory_limit="768m",
        default_pids_limit=96,
        cache_mount_path="/tmp/.gradle",
        prepare_command="gradle --no-daemon classes",
    ),
    "go": RuntimeSpec(
        id="go",
        label="Go 1.22",
        image="golang:1.22-alpine",
        support_status="implemented",
        languages=("go",),
        package_managers=("go",),
        cache_env={
            "GOCACHE": "/tmp/.go-cache",
            "GOPATH": "/tmp/go",
            "GOMODCACHE": "/tmp/go/pkg/mod",
        },
        default_tmpfs_size="256m",
        default_pids_limit=128,
        cache_mount_path="/tmp/go",
        prepare_command="go mod download",
    ),
    "rust": RuntimeSpec(
        id="rust",
        label="Rust 1.80",
        image="rust:1.80-slim",
        support_status="implemented",
        languages=("rust",),
        package_managers=("cargo",),
        cache_env={
            "CARGO_HOME": "/tmp/.cargo",
        },
        default_tmpfs_size="256m",
        default_memory_limit="768m",
        default_pids_limit=96,
        cache_mount_path="/tmp/.cargo",
        prepare_command="cargo fetch",
    ),
    "c_cpp": RuntimeSpec(
        id="c_cpp",
        label="C / C++ (GCC 14)",
        image="gcc:14",
        support_status="implemented",
        languages=("c", "cpp"),
        package_managers=("cmake", "make"),
        default_tmpfs_size="128m",
    ),
    "kotlin": RuntimeSpec(
        id="kotlin",
        label="Kotlin 1.9 (JDK 17)",
        image="zenika/kotlin:1.9-jdk17",
        support_status="partially_supported",
        languages=("kotlin",),
        package_managers=("gradle",),
        default_tmpfs_size="256m",
        default_memory_limit="768m",
        default_pids_limit=96,
        notes="BLOCKED: zenika/kotlin:1.9-jdk17 is not published on Docker Hub and no Docker Official standalone kotlinc image exists; provide a trusted internal Kotlin image to enable execution.",
    ),
    "swift": RuntimeSpec(
        id="swift",
        label="Swift 5.10",
        image="swift:5.10-jammy",
        support_status="implemented",
        languages=("swift",),
        package_managers=("swiftpm",),
        default_tmpfs_size="256m",
        default_memory_limit="768m",
        default_pids_limit=96,
        notes="Uses official swift:5.10-jammy compiler image (swift:5.10-slim is runtime-only without swiftc).",
    ),
    "dart": RuntimeSpec(
        id="dart",
        label="Dart 3.5",
        image="dart:3.5-sdk",
        support_status="implemented",
        languages=("dart",),
        package_managers=("pub",),
        cache_env={
            "PUB_CACHE": "/tmp/.pub-cache",
        },
        default_tmpfs_size="128m",
        notes="Standalone Dart CLI runtime; requires dart:3.5-sdk image pull via controlled image policy.",
    ),
    "r": RuntimeSpec(
        id="r",
        label="R 4.4",
        image="r-base:4.4.1",
        support_status="implemented",
        languages=("r",),
        package_managers=(),
        default_tmpfs_size="128m",
        notes="Uses Rscript for isolated statistical execution; requires r-base:4.4.1 image pull.",
    ),
    "bash": RuntimeSpec(
        id="bash",
        label="Bash 5 (Debian Slim)",
        image="python:3.12-slim",
        support_status="tested",
        languages=("bash", "shell"),
        package_managers=(),
        default_tmpfs_size="64m",
        notes="Runs GNU Bash 5.2 inside the isolated python:3.12-slim sandbox with --network none.",
    ),
    "sql": RuntimeSpec(
        id="sql",
        label="SQL (Isolated SQLite 3)",
        image="python:3.12-slim",
        support_status="tested",
        languages=("sql",),
        package_managers=(),
        cache_env={
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
        },
        default_tmpfs_size="64m",
        notes="Executes SQL statements against a fresh ephemeral SQLite database inside Docker (zero host DB access).",
    ),
    "php": RuntimeSpec(
        id="php",
        label="PHP (Composer 2)",
        image="composer:2",
        support_status="implemented",
        languages=("php",),
        package_managers=("composer",),
        cache_env={
            "COMPOSER_HOME": "/tmp/.composer",
        },
        default_tmpfs_size="128m",
        cache_mount_path="/tmp/.composer",
    ),
    "ruby": RuntimeSpec(
        id="ruby",
        label="Ruby 3.3",
        image="ruby:3.3-slim",
        support_status="partially_supported",
        languages=("ruby",),
        package_managers=("bundler",),
        cache_env={
            "BUNDLE_USER_HOME": "/tmp/.bundle",
            "GEM_HOME": "/tmp/.gem",
        },
        default_tmpfs_size="128m",
        notes="Detection and basic execution configured; image pull requires explicit approval.",
    ),
    "dotnet": RuntimeSpec(
        id="dotnet",
        label=".NET 8 SDK",
        image="mcr.microsoft.com/dotnet/sdk:8.0",
        support_status="partially_supported",
        languages=("csharp",),
        package_managers=("nuget", "dotnet"),
        cache_env={
            "DOTNET_CLI_HOME": "/tmp/.dotnet",
            "NUGET_PACKAGES": "/tmp/.nuget/packages",
            "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
        },
        default_tmpfs_size="256m",
        default_memory_limit="768m",
        default_pids_limit=96,
        notes="Detection and static checks implemented; image pull requires explicit approval.",
    ),
    "data_science": RuntimeSpec(
        id="data_science",
        label="Python Data Science / Notebooks",
        image="python:3.12-slim",
        support_status="partially_supported",
        languages=("python",),
        package_managers=("pip", "poetry"),
        cache_env={
            "PIP_CACHE_DIR": "/tmp/.pip",
            "PYTHONUSERBASE": "/tmp/.pip/user",
            "MPLCONFIGDIR": "/tmp/.matplotlib",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        default_tmpfs_size="256m",
        default_memory_limit="768m",
        cache_mount_path="/tmp/.pip",
        notes="Validates .ipynb structure and Python scripts; heavy ML packages require approved network install.",
    ),
    "flutter": RuntimeSpec(
        id="flutter",
        label="Flutter / Dart",
        image=None,
        support_status="partially_supported",
        languages=("dart",),
        package_managers=("pub",),
        notes="Static project detection and pubspec.yaml inspection supported; no pinned SDK container image bundled.",
    ),
    "android": RuntimeSpec(
        id="android",
        label="Android (Gradle)",
        image=None,
        support_status="unsupported",
        languages=("kotlin", "java"),
        package_managers=("gradle",),
        notes="Project detection supported; Android SDK/emulator runtime is not supported inside isolated sandboxes.",
    ),
    "static": RuntimeSpec(
        id="static",
        label="Static HTML/CSS/JS (Python HTTP)",
        image="python:3.12-slim",
        support_status="tested",
        languages=("html", "css", "javascript"),
        package_managers=(),
        cache_env={
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
        },
        default_tmpfs_size="64m",
        notes="Serves static HTML/CSS/JS sites via isolated Python HTTP server.",
    ),
}

# Derived allowlist — single source of truth across runner, terminal, verifier, and service manager
ALLOWED_CONTAINER_IMAGES: set[str] = {
    spec.image for spec in RUNTIME_REGISTRY.values() if spec.image
}

# Backward-compatible dict view used by existing code
RUNTIME_PROFILES: dict[str, dict[str, Any]] = {
    key: {
        "label": spec.label,
        "image": spec.image,
        "shell": list(spec.shell),
        "support_status": spec.support_status,
        "cache_env": dict(spec.cache_env),
        "tmpfs_size": spec.default_tmpfs_size,
        "memory_limit": spec.default_memory_limit,
        "pids_limit": spec.default_pids_limit,
        "cache_mount_path": spec.cache_mount_path,
        "prepare_command": spec.prepare_command,
    }
    for key, spec in RUNTIME_REGISTRY.items()
    if spec.image
}


def get_runtime_spec(runtime: Optional[str]) -> RuntimeSpec:
    key = (runtime or "python").strip().lower()
    aliases = {
        "py": "python",
        "python3": "python",
        "js": "javascript",
        "ts": "typescript",
        "nodejs": "node",
        "maven": "java",
        "mvn": "java",
        "java17": "java",
        "c": "c_cpp",
        "cpp": "c_cpp",
        "gcc": "c_cpp",
        "csharp": "dotnet",
        "cs": "dotnet",
        "rb": "ruby",
        "sh": "bash",
        "shell": "bash",
        "sqlite": "sql",
        "sqlite3": "sql",
        "kt": "kotlin",
        "rscript": "r",
        "golang": "go",
        "rs": "rust",
        "static-html": "static",
        "html": "static",
    }
    resolved = aliases.get(key, key)
    if resolved not in RUNTIME_REGISTRY:
        allowed = ", ".join(sorted(RUNTIME_REGISTRY.keys()))
        raise ValueError(f"Unsupported runtime '{key}'. Allowed: {allowed}")
    return RUNTIME_REGISTRY[resolved]


def is_allowlisted_image(image: str) -> bool:
    return (image or "").strip() in ALLOWED_CONTAINER_IMAGES


def find_runtime_for_image(image: str) -> Optional[RuntimeSpec]:
    clean = (image or "").strip()
    for spec in RUNTIME_REGISTRY.values():
        if spec.image == clean:
            return spec
    return None


def list_runtime_registry(local_images: Optional[set[str]] = None) -> list[dict[str, Any]]:
    return [spec.to_dict(local_images) for spec in RUNTIME_REGISTRY.values()]


@dataclass(frozen=True)
class DatabaseRuntimeSpec:
    """Pinned database verification metadata with honest non-root/read-only compatibility."""

    id: str
    label: str
    pinned_image: str
    default_port: int
    supports_hardened_non_root: bool
    supports_read_only_root: bool
    tmpfs_paths: tuple[str, ...] = ("/tmp",)
    memory_limit: str = "256m"
    pids_limit: int = 64
    limitation_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "pinned_image": self.pinned_image,
            "default_port": self.default_port,
            "supports_hardened_non_root": self.supports_hardened_non_root,
            "supports_read_only_root": self.supports_read_only_root,
            "tmpfs_paths": list(self.tmpfs_paths),
            "memory_limit": self.memory_limit,
            "pids_limit": self.pids_limit,
            "limitation_reason": self.limitation_reason,
        }


# Kept separate from ALLOWED_CONTAINER_IMAGES so untrusted user code can never launch DB images.
DATABASE_RUNTIME_REGISTRY: dict[str, DatabaseRuntimeSpec] = {
    "sqlite": DatabaseRuntimeSpec(
        id="sqlite",
        label="SQLite 3 (Ephemeral)",
        pinned_image="python:3.12-slim",
        default_port=0,
        supports_hardened_non_root=True,
        supports_read_only_root=True,
        tmpfs_paths=("/tmp",),
        memory_limit="256m",
        pids_limit=32,
        limitation_reason="",
    ),
    "redis": DatabaseRuntimeSpec(
        id="redis",
        label="Redis 7.2",
        pinned_image="redis:7.2-alpine",
        default_port=6379,
        supports_hardened_non_root=True,
        supports_read_only_root=True,
        tmpfs_paths=("/tmp",),
        memory_limit="256m",
        pids_limit=64,
        limitation_reason="",
    ),
    "postgresql": DatabaseRuntimeSpec(
        id="postgresql",
        label="PostgreSQL 16",
        pinned_image="postgres:16.4-alpine",
        default_port=5432,
        supports_hardened_non_root=False,
        supports_read_only_root=False,
        tmpfs_paths=("/tmp", "/var/lib/postgresql/data", "/var/run/postgresql"),
        memory_limit="512m",
        pids_limit=128,
        limitation_reason=(
            "Official postgres:16.4-alpine entrypoint requires root init/chown and writable "
            "data/socket directories; cannot run unmodified under UID 65534:65534, --read-only, and --cap-drop ALL."
        ),
    ),
    "mysql": DatabaseRuntimeSpec(
        id="mysql",
        label="MySQL 8.0",
        pinned_image="mysql:8.0.39",
        default_port=3306,
        supports_hardened_non_root=False,
        supports_read_only_root=False,
        tmpfs_paths=("/tmp", "/var/lib/mysql", "/var/run/mysqld"),
        memory_limit="768m",
        pids_limit=128,
        limitation_reason=(
            "Official mysql:8.0.39 entrypoint requires root init/chown and writable "
            "data/socket directories; cannot run unmodified under UID 65534:65534, --read-only, and --cap-drop ALL."
        ),
    ),
    "mongodb": DatabaseRuntimeSpec(
        id="mongodb",
        label="MongoDB 7.0",
        pinned_image="mongo:7.0.14",
        default_port=27017,
        supports_hardened_non_root=False,
        supports_read_only_root=False,
        tmpfs_paths=("/tmp", "/data/db"),
        memory_limit="512m",
        pids_limit=128,
        limitation_reason=(
            "Official mongo:7.0.14 entrypoint requires root chown and writable /data/db; "
            "cannot run unmodified under UID 65534:65534, --read-only, and --cap-drop ALL."
        ),
    ),
}

ALLOWED_DB_IMAGES: set[str] = {
    spec.pinned_image for spec in DATABASE_RUNTIME_REGISTRY.values()
}


def get_database_runtime_spec(db_type: str) -> Optional[DatabaseRuntimeSpec]:
    key = (db_type or "").strip().lower()
    aliases = {"postgres": "postgresql", "mongo": "mongodb", "sqlite3": "sqlite"}
    return DATABASE_RUNTIME_REGISTRY.get(aliases.get(key, key))


# Pre-built rootless/read-only overrides (buildable from app/sandbox/hardened_db_images/).
# Kept strictly separate from ALLOWED_CONTAINER_IMAGES; never auto-pulled or auto-built.
HARDENED_DB_IMAGE_SPECS: dict[str, DatabaseRuntimeSpec] = {
    "postgresql": DatabaseRuntimeSpec(
        id="postgresql",
        label="PostgreSQL 16 (Hardened Rootless)",
        pinned_image="ascen-hardened-postgres:16.4",
        default_port=5432,
        supports_hardened_non_root=True,
        supports_read_only_root=True,
        tmpfs_paths=("/tmp", "/var/lib/postgresql/data", "/var/run/postgresql"),
        memory_limit="512m",
        pids_limit=128,
        limitation_reason="",
    ),
    "mysql": DatabaseRuntimeSpec(
        id="mysql",
        label="MySQL 8.0 (Hardened Rootless)",
        pinned_image="ascen-hardened-mysql:8.0.39",
        default_port=3306,
        supports_hardened_non_root=True,
        supports_read_only_root=True,
        tmpfs_paths=("/tmp", "/var/lib/mysql", "/var/run/mysqld"),
        memory_limit="768m",
        pids_limit=128,
        limitation_reason="",
    ),
    "mongodb": DatabaseRuntimeSpec(
        id="mongodb",
        label="MongoDB 7.0 (Hardened Rootless)",
        pinned_image="ascen-hardened-mongo:7.0.14",
        default_port=27017,
        supports_hardened_non_root=True,
        supports_read_only_root=True,
        tmpfs_paths=("/tmp", "/data/db"),
        memory_limit="512m",
        pids_limit=128,
        limitation_reason="",
    ),
}

ALLOWED_HARDENED_DB_IMAGES: set[str] = {
    spec.pinned_image for spec in HARDENED_DB_IMAGE_SPECS.values()
}


def resolve_hardened_db_spec(
    db_type: str,
    local_images: Optional[set[str]] = None,
) -> Optional[DatabaseRuntimeSpec]:
    """Returns a rootless/read-only DatabaseRuntimeSpec when available.

    Prefers pre-built local images in HARDENED_DB_IMAGE_SPECS ONLY when already
    present in ``local_images`` (never auto-pulls or auto-builds). Otherwise
    falls back to the standard DATABASE_RUNTIME_REGISTRY entry so unmodified
    official images remain honestly marked ``supports_hardened_non_root=False``.
    """
    key = (db_type or "").strip().lower()
    aliases = {"postgres": "postgresql", "mongo": "mongodb", "sqlite3": "sqlite"}
    resolved_key = aliases.get(key, key)
    hardened = HARDENED_DB_IMAGE_SPECS.get(resolved_key)
    if hardened and local_images and hardened.pinned_image in local_images:
        return hardened
    return DATABASE_RUNTIME_REGISTRY.get(resolved_key)

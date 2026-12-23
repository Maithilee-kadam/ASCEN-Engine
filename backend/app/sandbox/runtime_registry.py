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
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
        },
        default_tmpfs_size="128m",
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
        },
        default_tmpfs_size="128m",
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
        },
        default_tmpfs_size="128m",
    ),
    "typescript": RuntimeSpec(
        id="typescript",
        label="TypeScript (Node 20)",
        image="node:20-alpine",
        support_status="implemented",
        languages=("typescript",),
        package_managers=("npm", "pnpm", "yarn"),
        cache_env={
            "npm_config_cache": "/tmp/.npm",
            "NPM_CONFIG_UPDATE_NOTIFIER": "false",
        },
        default_tmpfs_size="128m",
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
        },
        default_tmpfs_size="256m",
        default_memory_limit="768m",
        default_pids_limit=96,
        notes="Uses /tmp/.m2 for non-root read-only rootfs compatibility; jansi native warning is harmless under tmpfs noexec.",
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
        },
        default_tmpfs_size="256m",
        default_memory_limit="768m",
        default_pids_limit=96,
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
            "MPLCONFIGDIR": "/tmp/.matplotlib",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        default_tmpfs_size="256m",
        default_memory_limit="768m",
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
        "dart": "flutter",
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

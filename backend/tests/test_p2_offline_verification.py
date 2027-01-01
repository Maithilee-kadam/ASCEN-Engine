"""P2 offline verification regression tests.

Covers:
- Gradle Groovy (build.gradle / settings.gradle) & Kotlin DSL (build.gradle.kts / settings.gradle.kts)
- Gradle offline build and test stages (--offline --no-daemon) with read-only cache mount
- Maven offline cache detection and build/test execution (mvn -B -o)
- npm offline node_modules & pre-warmed cache detection
- Distinguishing missing cached deps (NOT EXECUTED) from real build/test errors (FAILED)
- Missing/empty cache behavior (never assumed, never downloads)
- No-network guarantees (allow_network=False everywhere, --network none)
- Read-only Docker cache mount validation & security enforcement
"""

from pathlib import Path
import pytest

from app.core.exceptions import ValidationError
from app.sandbox.docker_runner import DockerSandboxRunner, ExecutionResult, SandboxConfig
from app.sandbox.universal_verifier import (
    JavaSpringAdapter,
    STATUS_FAILED,
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    UniversalVerificationEngine,
    detect_offline_dependency_cache,
    detect_project_profile,
)


class _RecordingMockRunner:
    def __init__(self, *, available: bool = True, results_by_cmd: dict[str, ExecutionResult] | None = None):
        self.available = available
        self.results_by_cmd = results_by_cmd or {}
        self.configs: list[SandboxConfig] = []

    def detect_availability(self):
        return {"available": self.available, "mode": "docker_isolated"} if self.available else {"available": False, "reason": "no docker"}

    async def execute_in_sandbox(self, *, user_id: str, workspace_dir: Path, config: SandboxConfig):
        self.configs.append(config)
        cmd_str = " ".join(config.command)
        for marker, res in self.results_by_cmd.items():
            if marker in cmd_str:
                return res
        return ExecutionResult(
            execution_id="exec-ok",
            status="passed",
            isolated=True,
            exit_code=0,
            stdout="ok",
        )


def _make_gradle_cache(root: Path) -> Path:
    d = root / "gradle" / "caches" / "modules-2" / "files-2.1"
    d.mkdir(parents=True)
    (d / "spring-web.jar").write_bytes(b"fake-jar")
    return root / "gradle"


def _make_maven_cache(root: Path) -> Path:
    d = root / "maven" / "repository" / "org" / "springframework"
    d.mkdir(parents=True)
    (d / "spring-web.pom").write_text("<project/>", encoding="utf-8")
    return root / "maven"


def _make_npm_cache(root: Path) -> Path:
    d = root / "npm" / "_cacache" / "index-v5"
    d.mkdir(parents=True)
    (d / "entry").write_text("cached", encoding="utf-8")
    return root / "npm"


def test_gradle_groovy_and_kotlin_dsl_build_and_test_stages():
    ad = JavaSpringAdapter()

    groovy_files = {
        "backend/build.gradle": "plugins { id 'org.springframework.boot' version '3.2.5' }\n",
        "backend/settings.gradle": "rootProject.name = 'hms'\n",
        "backend/src/main/java/com/app/App.java": "public class App {}\n",
    }
    groovy_prof = detect_project_profile(groovy_files, "hms-groovy")
    assert ad.matches(groovy_prof, groovy_files) is True
    b_stages = ad.build_stages(groovy_prof, groovy_files)
    t_stages = ad.test_stages(groovy_prof, groovy_files)
    assert len(b_stages) == 1 and b_stages[0].adapter == "gradle"
    assert "--offline" in " ".join(b_stages[0].config.command)
    assert b_stages[0].config.allow_network is False
    assert len(t_stages) == 1 and t_stages[0].adapter == "gradle"
    assert "gradle test --offline" in " ".join(t_stages[0].config.command)
    assert t_stages[0].config.allow_network is False

    kts_files = {
        "backend/build.gradle.kts": "plugins { id(\"org.springframework.boot\") version \"3.2.5\" }\n",
        "backend/settings.gradle.kts": "rootProject.name = \"hms\"\n",
        "backend/src/main/java/com/app/App.java": "public class App {}\n",
    }
    kts_prof = detect_project_profile(kts_files, "hms-kts")
    assert ad.matches(kts_prof, kts_files) is True
    kb_stages = ad.build_stages(kts_prof, kts_files)
    kt_stages = ad.test_stages(kts_prof, kts_files)
    assert len(kb_stages) == 1 and "--offline" in " ".join(kb_stages[0].config.command)
    assert len(kt_stages) == 1 and "gradle test --offline" in " ".join(kt_stages[0].config.command)
    assert kb_stages[0].config.allow_network is False
    assert kt_stages[0].config.allow_network is False


def test_offline_cache_detection_rejects_empty_dirs_and_verifies_artifacts(tmp_path: Path):
    cache_root = tmp_path / "caches"
    # Empty directories MUST NOT be accepted as valid caches
    (cache_root / "maven" / "repository").mkdir(parents=True)
    (cache_root / "gradle" / "caches").mkdir(parents=True)
    (cache_root / "npm" / "_cacache").mkdir(parents=True)
    assert detect_offline_dependency_cache("maven", cache_root=cache_root)["available"] is False
    assert detect_offline_dependency_cache("gradle", cache_root=cache_root)["available"] is False
    assert detect_offline_dependency_cache("npm", cache_root=cache_root)["available"] is False

    # Populated caches MUST verify cleanly with exact allowlisted mount targets
    _make_maven_cache(cache_root)
    _make_gradle_cache(cache_root)
    _make_npm_cache(cache_root)

    mv = detect_offline_dependency_cache("maven", cache_root=cache_root)
    gr = detect_offline_dependency_cache("gradle", cache_root=cache_root)
    np = detect_offline_dependency_cache("npm", cache_root=cache_root)
    assert mv["available"] is True and mv["mount_target"] == "/tmp/.m2"
    assert gr["available"] is True and gr["mount_target"] == "/tmp/.gradle"
    assert np["available"] is True and np["mount_target"] == "/tmp/.npm"

    # Non-empty workspace node_modules also satisfies npm offline detection
    ws = tmp_path / "ws"
    (ws / "frontend" / "node_modules" / "react").mkdir(parents=True)
    np_ws = detect_offline_dependency_cache("npm", workspace_dir=ws, subdir="frontend", cache_root=tmp_path / "none")
    assert np_ws["available"] is True and np_ws["source"] == "workspace_node_modules"


@pytest.mark.asyncio
async def test_gradle_offline_executes_with_ro_cache_mount_and_never_enables_network(tmp_path: Path):
    cache_root = tmp_path / "caches"
    gradle_cache = _make_gradle_cache(cache_root)
    ws = tmp_path / "ws"
    ws.mkdir()

    files = {
        "backend/build.gradle": "plugins { id 'org.springframework.boot' version '3.2.5' }\n",
        "backend/settings.gradle": "rootProject.name = 'hms'\n",
        "backend/src/main/resources/application.properties": "server.port=8080\n",
        "backend/src/main/java/com/app/PatientController.java": (
            "@RestController public class PatientController {}\n"
        ),
    }

    runner = _RecordingMockRunner(available=True)
    eng = UniversalVerificationEngine(runner=runner)
    rep = await eng.verify(
        user_id="u1",
        files=files,
        project_name="hms-gradle",
        workspace_dir=ws,
        allow_network=False,
        cache_root=cache_root,
    )
    assert rep["stages"]["dependencies"] == STATUS_PASSED
    assert rep["stages"]["build"] == STATUS_PASSED
    assert rep["stages"]["tests"] == STATUS_PASSED
    assert len(runner.configs) == 2
    for cfg in runner.configs:
        assert cfg.allow_network is False
        assert cfg.read_only_cache_mounts == ((str(gradle_cache.resolve()), "/tmp/.gradle"),)


@pytest.mark.asyncio
async def test_maven_offline_distinguishes_missing_cached_dep_from_real_compile_error(tmp_path: Path):
    cache_root = tmp_path / "caches"
    maven_cache = _make_maven_cache(cache_root)
    ws = tmp_path / "ws"
    ws.mkdir()

    files = {
        "backend/pom.xml": (
            "<project><parent><groupId>org.springframework.boot</groupId>"
            "<artifactId>spring-boot-starter-parent</artifactId><version>3.2.5</version></parent>"
            "<dependencies><dependency><artifactId>spring-boot-starter-web</artifactId></dependency></dependencies></project>"
        ),
        "backend/src/main/resources/application.properties": "server.port=8080\n",
        "backend/src/main/java/com/app/PatientController.java": "@RestController public class PatientController {}\n",
    }

    # Case A: Missing artifact in offline cache -> NOT EXECUTED (not falsely FAILED!)
    miss_runner = _RecordingMockRunner(
        available=True,
        results_by_cmd={
            "mvn -B -o": ExecutionResult(
                execution_id="exec-miss",
                status="failed",
                isolated=True,
                exit_code=1,
                stderr="Cannot access central in offline mode and the artifact org.xerial:sqlite-jdbc has not been downloaded from it before.",
            )
        },
    )
    rep_miss = await UniversalVerificationEngine(runner=miss_runner).verify(
        user_id="u1",
        files=files,
        project_name="hms-mvn-miss",
        workspace_dir=ws,
        allow_network=False,
        cache_root=cache_root,
    )
    assert rep_miss["stages"]["build"] == STATUS_NOT_EXECUTED
    assert rep_miss["stages"]["tests"] == STATUS_NOT_EXECUTED
    assert rep_miss["overall_status"] != "FAILED"
    assert any("missing from the offline cache" in r for r in rep_miss["not_executed_reasons"])
    assert miss_runner.configs[0].read_only_cache_mounts == ((str(maven_cache.resolve()), "/tmp/.m2"),)

    # Case B: Genuine compilation error -> FAILED
    err_runner = _RecordingMockRunner(
        available=True,
        results_by_cmd={
            "mvn -B -o -q test-compile": ExecutionResult(
                execution_id="exec-err",
                status="failed",
                isolated=True,
                exit_code=1,
                stderr="[ERROR] COMPILATION ERROR : cannot find symbol: class MissingRepo",
            )
        },
    )
    rep_err = await UniversalVerificationEngine(runner=err_runner).verify(
        user_id="u1",
        files=files,
        project_name="hms-mvn-err",
        workspace_dir=ws,
        allow_network=False,
        cache_root=cache_root,
    )
    assert rep_err["stages"]["build"] == STATUS_FAILED
    assert rep_err["overall_status"] == "FAILED"


@pytest.mark.asyncio
async def test_missing_cache_skips_gradle_and_npm_honestly_without_running_commands(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    files = {
        "backend/build.gradle": "plugins { id 'org.springframework.boot' version '3.2.5' }\n",
        "backend/src/main/resources/application.properties": "server.port=8080\n",
        "backend/src/main/java/com/app/AppController.java": "@CrossOrigin(origins = \"http://localhost:5173\") @RestController public class AppController {}\n",
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"18.3.1"},"scripts":{"build":"vite build","test":"vitest run"}}',
        "frontend/src/App.jsx": "export default () => null;\n",
    }
    runner = _RecordingMockRunner(available=True)
    rep = await UniversalVerificationEngine(runner=runner).verify(
        user_id="u1",
        files=files,
        project_name="hms-no-cache",
        workspace_dir=ws,
        allow_network=False,
        cache_root=tmp_path / "empty_caches",
    )
    assert rep["stages"]["dependencies"] == STATUS_NOT_EXECUTED
    assert rep["stages"]["build"] == STATUS_NOT_EXECUTED
    assert rep["stages"]["tests"] == STATUS_NOT_EXECUTED
    assert rep["overall_status"] == "PARTIALLY VERIFIED"
    assert runner.configs == []  # Zero container runs attempted when offline caches are missing
    assert rep["not_executed_reasons"]


@pytest.mark.asyncio
async def test_npm_runs_offline_only_when_workspace_node_modules_exists(tmp_path: Path):
    ws = tmp_path / "ws"
    (ws / "frontend" / "node_modules" / "vite").mkdir(parents=True)
    files = {
        "frontend/package.json": '{"name":"fe","dependencies":{"react":"18.3.1"},"scripts":{"build":"vite build","test":"vitest run"}}',
        "frontend/src/App.jsx": "export default () => null;\n",
    }
    runner = _RecordingMockRunner(available=True)
    rep = await UniversalVerificationEngine(runner=runner).verify(
        user_id="u1",
        files=files,
        project_name="fe-nm",
        workspace_dir=ws,
        allow_network=False,
        cache_root=tmp_path / "empty_caches",
    )
    assert rep["stages"]["build"] == STATUS_PASSED
    assert rep["stages"]["tests"] == STATUS_PASSED
    assert all(not c.allow_network for c in runner.configs)


def test_docker_runner_enforces_read_only_allowlisted_cache_mounts(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    gradle_cache = _make_gradle_cache(tmp_path / "caches")
    runner = DockerSandboxRunner()

    args = runner.build_docker_args(
        container_name="ascen-p2-test",
        workspace_dir=ws,
        config=SandboxConfig(
            image="gradle:8-jdk17",
            command=["sh", "-c", "gradle compileJava --offline"],
            allow_network=False,
            read_only_cache_mounts=((str(gradle_cache), "/tmp/.gradle"),),
        ),
    )
    assert "--network" in args and args[args.index("--network") + 1] == "none"
    assert "--cap-drop" in args and args[args.index("--cap-drop") + 1] == "ALL"
    assert "--read-only" in args
    assert f"{gradle_cache.resolve()}:/tmp/.gradle:ro" in args

    # Reject non-allowlisted target path
    with pytest.raises(ValidationError):
        runner.build_docker_args(
            container_name="ascen-p2-bad1",
            workspace_dir=ws,
            config=SandboxConfig(
                image="gradle:8-jdk17",
                command=["sh", "-c", "true"],
                read_only_cache_mounts=((str(gradle_cache), "/etc/evil"),),
            ),
        )

    # Reject .env host path
    env_dir = tmp_path / ".env"
    env_dir.mkdir()
    with pytest.raises(ValidationError):
        runner.build_docker_args(
            container_name="ascen-p2-bad2",
            workspace_dir=ws,
            config=SandboxConfig(
                image="gradle:8-jdk17",
                command=["sh", "-c", "true"],
                read_only_cache_mounts=((str(env_dir), "/tmp/.gradle"),),
            ),
        )

    # Reject non-existent cache dir
    with pytest.raises(ValidationError):
        runner.build_docker_args(
            container_name="ascen-p2-bad3",
            workspace_dir=ws,
            config=SandboxConfig(
                image="gradle:8-jdk17",
                command=["sh", "-c", "true"],
                read_only_cache_mounts=((str(tmp_path / "missing_dir"), "/tmp/.gradle"),),
            ),
        )

"""Focused regression tests for Java container org.sqlite.tmpdir configuration."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.exceptions import ValidationError
from app.sandbox.runtime_registry import RUNTIME_PROFILES, get_runtime_spec
from app.sandbox.service_manager import WorkspaceServiceManager


def _make_manager(tmp_path: Path) -> tuple[WorkspaceServiceManager, Path]:
    ws_root = (tmp_path / "user1" / "workspaces" / "ws1").resolve()
    ws_files = ws_root / "files"
    ws_files.mkdir(parents=True, exist_ok=True)
    mgr = WorkspaceServiceManager.__new__(WorkspaceServiceManager)
    mgr.ws_service = SimpleNamespace(get_files_dir=lambda uid, wid: ws_files)
    mgr.runner = SimpleNamespace(validate_workspace_path=lambda uid, p: ws_root)
    return mgr, ws_root


def test_java_and_gradle_runtime_specs_set_sqlite_tmpdir():
    java_spec = get_runtime_spec("java")
    assert java_spec.cache_env["MAVEN_CONFIG"] == "/tmp/.m2"
    assert java_spec.cache_env["MAVEN_OPTS"] == "-Duser.home=/tmp -Dmaven.repo.local=/tmp/.m2/repository"
    assert java_spec.cache_env["JAVA_TOOL_OPTIONS"] == "-Dorg.sqlite.tmpdir=/tmp/.m2/sqlite-tmp"
    assert java_spec.cache_mount_path == "/tmp/.m2"

    gradle_spec = get_runtime_spec("gradle")
    assert gradle_spec.cache_env["GRADLE_USER_HOME"] == "/tmp/.gradle"
    assert gradle_spec.cache_env["JAVA_TOOL_OPTIONS"] == "-Dorg.sqlite.tmpdir=/tmp/.gradle/sqlite-tmp"
    assert gradle_spec.cache_mount_path == "/tmp/.gradle"

    node_spec = get_runtime_spec("node")
    assert "JAVA_TOOL_OPTIONS" not in node_spec.cache_env


def test_java_docker_args_preserve_security_and_block_user_override(tmp_path: Path):
    mgr, ws_root = _make_manager(tmp_path)
    cache_dir = ws_root / ".ascen_cache" / "java"
    cache_dir.mkdir(parents=True, exist_ok=True)
    profile = RUNTIME_PROFILES["java"]

    args = mgr._build_service_docker_args(
        container_name="ascen-test-java",
        workspace_id="ws1",
        user_id="user1",
        service_id="svc1",
        service_name="backend",
        workspace_dir=ws_root / "files",
        subdir="backend",
        image=profile["image"],
        profile=profile,
        command="java -jar target/app.jar",
        allow_inter_service_network=False,
        allow_outbound_network=False,
        allow_loopback_preview=False,
        network_name=None,
        host_port=None,
        container_port=8080,
        cpu_limit="1.0",
        memory_limit="768m",
        pids_limit=96,
        tmpfs_size="256m",
        extra_env={"JAVA_TOOL_OPTIONS": "-javaagent:/workspace/evil.jar", "CUSTOM_FLAG": "1"},
        cache_mount=(cache_dir, profile["cache_mount_path"]),
    )

    assert "--read-only" in args
    assert "ALL" in args and "--cap-drop" in args
    assert "no-new-privileges" in args
    assert "65534:65534" in args
    assert "/tmp:rw,noexec,nosuid,size=256m" in args
    assert "--network" in args and args[args.index("--network") + 1] == "none"
    assert f"{cache_dir.resolve()}:/tmp/.m2:rw" in args

    env_vals = [args[i + 1] for i, tok in enumerate(args) if tok == "-e" and i + 1 < len(args)]
    assert "JAVA_TOOL_OPTIONS=-Dorg.sqlite.tmpdir=/tmp/.m2/sqlite-tmp" in env_vals
    assert not any("evil.jar" in e for e in env_vals)
    assert "CUSTOM_FLAG=1" in env_vals


def test_ensure_workspace_runtime_cache_creates_sqlite_tmp_without_warming_cold_cache(tmp_path: Path):
    mgr, ws_root = _make_manager(tmp_path)
    profile = RUNTIME_PROFILES["java"]

    mount1, is_cold1 = mgr._ensure_workspace_runtime_cache("user1", "ws1", "java", profile)
    assert mount1 is not None
    cache_dir, mount_path = mount1
    assert mount_path == "/tmp/.m2"
    assert is_cold1 is True
    sqlite_tmp = cache_dir / "sqlite-tmp"
    assert sqlite_tmp.is_dir()

    # Re-checking when ONLY sqlite-tmp exists must still report cold so Maven prepare is not skipped
    _, is_cold2 = mgr._ensure_workspace_runtime_cache("user1", "ws1", "java", profile)
    assert is_cold2 is True

    # Once Maven populates repository/, cache is reported warm
    (cache_dir / "repository").mkdir()
    _, is_cold3 = mgr._ensure_workspace_runtime_cache("user1", "ws1", "java", profile)
    assert is_cold3 is False

    # Node runtime must NOT create sqlite-tmp
    node_mount, _ = mgr._ensure_workspace_runtime_cache("user1", "ws1", "node", RUNTIME_PROFILES["node"])
    assert node_mount is not None
    assert not (node_mount[0] / "sqlite-tmp").exists()


def test_ensure_workspace_runtime_cache_rejects_symlink_sqlite_tmp(tmp_path: Path):
    mgr, ws_root = _make_manager(tmp_path)
    profile = RUNTIME_PROFILES["java"]
    cache_dir = ws_root / ".ascen_cache" / "java"
    cache_dir.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir(parents=True, exist_ok=True)
    link = cache_dir / "sqlite-tmp"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this Windows host.")

    with pytest.raises(ValidationError):
        mgr._ensure_workspace_runtime_cache("user1", "ws1", "java", profile)

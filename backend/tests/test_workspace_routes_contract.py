import inspect

from app.api import multimodal as multimodal_api
from app.api import workspace as workspace_api
from app.api._refs import validate_project_ref
from app.main import app


EXPECTED_WORKSPACE_PATHS_AND_METHODS = {
    "/api/v1/workspaces": {"GET"},
    "/api/v1/workspaces/upload-zip": {"POST"},
    "/api/v1/workspaces/upload-folder": {"POST"},
    "/api/v1/workspaces/{workspace_id}": {"GET", "DELETE"},
    "/api/v1/workspaces/{workspace_id}/file": {"GET", "PUT"},
    "/api/v1/workspaces/{workspace_id}/file/rename": {"POST"},
    "/api/v1/workspaces/{workspace_id}/file/delete": {"POST"},
    "/api/v1/workspaces/{workspace_id}/files/upload": {"POST"},
    "/api/v1/workspaces/{workspace_id}/search": {"GET"},
    "/api/v1/workspaces/{workspace_id}/chats": {"GET", "POST"},
    "/api/v1/workspaces/{workspace_id}/chats/{chat_id}": {"PATCH", "DELETE"},
    "/api/v1/workspaces/{workspace_id}/chats/{chat_id}/activate": {"POST"},
    "/api/v1/workspaces/{workspace_id}/chat/clear": {"POST"},
    "/api/v1/workspaces/{workspace_id}/edit": {"POST"},
    "/api/v1/workspaces/{workspace_id}/agent/runs": {"GET"},
    "/api/v1/workspaces/{workspace_id}/agent/run": {"POST"},
    "/api/v1/workspaces/{workspace_id}/agent/{task_id}/cancel": {"POST"},
    "/api/v1/workspaces/{workspace_id}/agent/{task_id}/resume": {"POST"},
    "/api/v1/workspaces/{workspace_id}/agent/usage": {"GET"},
    "/api/v1/workspaces/{workspace_id}/ai-action": {"POST"},
    "/api/v1/workspaces/{workspace_id}/summary": {"GET"},
    "/api/v1/workspaces/{workspace_id}/api-map": {"GET"},
    "/api/v1/workspaces/{workspace_id}/related": {"GET"},
    "/api/v1/workspaces/{workspace_id}/universal/analyze": {"GET"},
    "/api/v1/workspaces/{workspace_id}/universal/blueprint": {"GET"},
    "/api/v1/workspaces/{workspace_id}/changes/apply-file": {"POST"},
    "/api/v1/workspaces/{workspace_id}/changes/reject-file": {"POST"},
    "/api/v1/workspaces/{workspace_id}/changes/apply": {"POST"},
    "/api/v1/workspaces/{workspace_id}/changes/reject": {"POST"},
    "/api/v1/workspaces/{workspace_id}/changes/undo": {"POST"},
    "/api/v1/workspaces/{workspace_id}/terminal/runtimes": {"GET"},
    "/api/v1/workspaces/{workspace_id}/terminal/history": {"GET"},
    "/api/v1/workspaces/{workspace_id}/terminal/run": {"POST"},
    "/api/v1/workspaces/{workspace_id}/terminal/{execution_id}/cancel": {"POST"},
    "/api/v1/workspaces/{workspace_id}/verify": {"POST"},
    "/api/v1/workspaces/{workspace_id}/runtimes": {"GET"},
    "/api/v1/workspaces/{workspace_id}/runtimes/pull": {"POST"},
    "/api/v1/workspaces/{workspace_id}/services": {"GET"},
    "/api/v1/workspaces/{workspace_id}/services/prepare": {"POST"},
    "/api/v1/workspaces/{workspace_id}/services/cleanup": {"POST"},
    "/api/v1/workspaces/{workspace_id}/services/start": {"POST"},
    "/api/v1/workspaces/{workspace_id}/services/{service_id}/stop": {"POST"},
    "/api/v1/workspaces/{workspace_id}/services/{service_id}/restart": {"POST"},
    "/api/v1/workspaces/{workspace_id}/services/{service_id}/logs": {"GET"},
    "/api/v1/workspaces/{workspace_id}/services/{service_id}/health": {"GET"},
    "/api/v1/workspaces/{workspace_id}/previews": {"GET"},
    "/api/v1/workspaces/{workspace_id}/previews/{service_id}/verify": {"POST"},
    "/api/v1/workspaces/{workspace_id}/previews/{service_id}/session": {"POST"},
    "/api/v1/workspaces/{workspace_id}/preview/{service_id}": {
        "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"
    },
    "/api/v1/workspaces/{workspace_id}/preview/{service_id}/{path}": {
        "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"
    },
    "/api/v1/workspaces/{workspace_id}/git-status": {"GET"},
    "/api/v1/workspaces/{workspace_id}/download": {"GET"},
}


def test_workspace_openapi_contract_preserved():
    spec = app.openapi()
    actual = {
        path: {m.upper() for m in ops.keys()}
        for path, ops in spec["paths"].items()
        if path.startswith("/api/v1/workspaces")
    }
    assert actual == EXPECTED_WORKSPACE_PATHS_AND_METHODS


def test_multimodal_uses_shared_refs_module():
    assert multimodal_api._validate_project_ref is validate_project_ref
    assert workspace_api._validate_project_ref is validate_project_ref
    assert "app.api._refs" in inspect.getsource(multimodal_api)


def test_workspace_module_exports_patchable_runner_symbols():
    assert isinstance(workspace_api._ACTIVE_WORKSPACE_RUNS, dict)
    assert inspect.iscoroutinefunction(workspace_api._run_workspace_agent_bg)
    assert hasattr(workspace_api, "coding_agent_loop")
    assert hasattr(workspace_api, "task_event_bus")
    assert hasattr(workspace_api, "SessionLocal")

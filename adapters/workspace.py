"""Workspace adapter for durable background agent tasks.

All file access is delegated to the existing local workspace API so its path,
symlink, secret-file, and workspace-root checks remain the source of truth.
Arbitrary command execution is intentionally not exposed through this adapter
until a genuine OS-enforced sandbox is available.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Dict
from urllib.parse import urlsplit

from worker.task_state import TaskRecord
from worker.worker import AdapterResult


_TOOL_ACTIONS = {
    "workspace_list_projects": "list_projects",
    "workspace_find_files": "find_files",
    "workspace_search_text": "search_text",
    "workspace_create_directory": "create_directory",
    "workspace_move_file": "move_file",
    "workspace_create_project": "create_project",
    "workspace_list_files": "list_files",
    "workspace_read_file": "read_file",
    "workspace_write_file": "write_file",
    "workspace_delete_file": "delete_file",
    "workspace_stop_project": "stop_project",
    "workspace_project_status": "project_status",
    "workspace_read_memory": "read_memory",
    "workspace_update_memory": "write_memory",
    "workspace_preview": "preview",
}


class WorkspaceAdapter:
    name = "workspace"

    def is_available(self) -> bool:
        base = os.environ.get("VIBE_CALLING_LOCAL_API", "http://127.0.0.1:8765")
        parsed = urlsplit(base)
        return parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}

    def initialize(self, **kwargs: Any) -> None:
        """No-op lifecycle hook; the local API owns workspace initialization."""
        return None

    def shutdown(self) -> None:
        return None

    def status(self) -> Dict[str, Any]:
        return {
            "adapter": self.name,
            "available": self.is_available(),
            "scope": "existing local workspace API",
            "arbitrary_commands": False,
        }

    def execute(self, task: TaskRecord, tool_name: str, args: Dict[str, Any]) -> AdapterResult:
        if tool_name in {"workspace_run_command", "workspace_start_project"}:
            return AdapterResult(
                ok=False,
                error="Local command execution is unavailable until a verified Windows OS sandbox is implemented.",
            )
        action = _TOOL_ACTIONS.get(tool_name)
        if not action:
            return AdapterResult(ok=False, error=f"Unsupported workspace tool: {tool_name}")
        payload = dict(args or {})
        payload["action"] = action
        if task.workspace_id and action not in {"list_projects", "create_project"}:
            payload.setdefault("project", task.workspace_id)
        if action == "delete_file":
            # Worker approval state is the confirmation boundary.
            payload["confirmed"] = True
        if action == "write_memory":
            memory = {}
            for key in ("summary", "goal", "stack", "decisions", "completed", "next_steps"):
                if key in payload:
                    memory[key] = payload.pop(key)
            payload["memory"] = memory
        if action == "move_file":
            payload["source"] = payload.pop("source", "")
            payload["destination"] = payload.pop("destination", "")
        base = os.environ.get("VIBE_CALLING_LOCAL_API", "http://127.0.0.1:8765").rstrip("/")
        url = base + "/api/workspace"
        request = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Host": urlsplit(base).netloc},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
                if len(raw) > 2 * 1024 * 1024:
                    return AdapterResult(ok=False, error="Workspace response exceeded the 2 MB limit.")
        except urllib.error.HTTPError as exc:
            return AdapterResult(ok=False, error=f"Workspace API returned HTTP {exc.code}.")
        except (urllib.error.URLError, TimeoutError, OSError):
            return AdapterResult(ok=False, error="Could not reach the local workspace API. Keep Vibe Calling running.")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return AdapterResult(ok=False, error="Workspace API returned invalid JSON.")
        if not isinstance(data, dict):
            return AdapterResult(ok=False, error="Workspace API returned an invalid response.")
        if data.get("error"):
            return AdapterResult(ok=False, error=str(data["error"])[:2000])
        return AdapterResult(ok=True, output=json.dumps(data, ensure_ascii=False)[:12000])

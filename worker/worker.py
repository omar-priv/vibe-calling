"""Vibe Calling Windows Agent Runtime v2 — background worker process.

Runs independently of the browser UI. Owns the durable task state machine,
polls the shared SQLite task store for queued work, and executes tool calls
already persisted in a task checkpoint through the available Browser/Computer
adapters. It stores tool-call records and checkpoints for recovery, but does
not call the model or generate further LLM turns. The sandbox adapter is
disabled until real OS-enforced isolation is implemented.

The worker is started by start.bat or supervised by Windows Task Scheduler in
the signed-in user's interactive session. The local HTTP API belongs to
server.py, not to this worker process.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Optional, Dict, Any, Callable

# Ensure the repo root is on sys.path so `server` and `adapters` import cleanly
# whether the worker is launched from start.bat or a packaged installer.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker.task_store import TaskStore  # noqa: E402
from worker.task_state import (  # noqa: E402
    TaskRecord, QUEUED, RUNNING, WAITING_FOR_APPROVAL, PAUSED,
    COMPLETED, FAILED, CANCELLED, INTERRUPTED, is_terminal, can_transition,
)

# --- Logging -----------------------------------------------------------

LOG_DIR = Path(os.environ.get("LOCALAPPDATA", Path.cwd())) / "Vibe Calling" / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOG_DIR / "worker.log"

logger = logging.getLogger("vibe-calling-worker")
logger.setLevel(logging.INFO)
_formatter = logging.Formatter(
    "%(asctime)s %(levelname)s [worker] %(message)s"
)
_file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
_file_handler.setFormatter(_formatter)
logger.addHandler(_file_handler)
_console_handler = logging.StreamHandler(sys.stdout)
_console_handler.setFormatter(_formatter)
logger.addHandler(_console_handler)

# Redact secrets from any log line that accidentally contains them.
SECRET_KEYS = {
    "api_key", "apikey", "authorization", "bearer", "token",
    "access_token", "refresh_token", "password", "secret", "client_secret",
    "cookie", "set_cookie", "pat", "session_id", "private_key",
}

_BEARER_SECRET_PATTERN = re.compile(r"(?i)\bBearer\s+[^\s,;]+")
_ASSIGNED_SECRET_PATTERN = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password)\s*[:=]\s*[^\s,;]+"
)


def _redact(obj: Any) -> Any:
    if isinstance(obj, dict):
        sanitized = {}
        for key, value in obj.items():
            normalized_key = str(key).casefold().replace("-", "_")
            sanitized[key] = "***REDACTED***" if normalized_key in SECRET_KEYS else _redact(value)
        return sanitized
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    if isinstance(obj, str):
        sanitized = _BEARER_SECRET_PATTERN.sub("Bearer ***REDACTED***", obj)
        return _ASSIGNED_SECRET_PATTERN.sub(r"\1=***REDACTED***", sanitized)
    return obj


def log_info(msg: str, **ctx: Any) -> None:
    if ctx:
        msg = msg + " | " + json.dumps(_redact(ctx), ensure_ascii=False)
    logger.info(msg)


def log_error(msg: str, **ctx: Any) -> None:
    if ctx:
        msg = msg + " | " + json.dumps(_redact(ctx), ensure_ascii=False)
    logger.error(msg)


# --- Adapter registry ---------------------------------------------------

class AdapterResult:
    """Result of executing one tool call through an adapter."""

    def __init__(
        self,
        ok: bool,
        output: str = "",
        error: Optional[str] = None,
        should_stop: bool = False,
        needs_approval: bool = False,
        approval_prompt: Optional[str] = None,
    ):
        self.ok = ok
        self.output = output
        self.error = error
        self.should_stop = should_stop
        self.needs_approval = needs_approval
        self.approval_prompt = approval_prompt


class Adapter:
    """Base class for capability adapters."""

    name: str = "adapter"

    def is_available(self) -> bool:
        return True

    def status(self) -> Dict[str, Any]:
        return {"adapter": self.name, "available": self.is_available()}

    def execute(
        self,
        task: TaskRecord,
        tool_name: str,
        args: Dict[str, Any],
    ) -> AdapterResult:
        raise NotImplementedError


# Adapters are imported lazily to avoid hard failures when optional deps
# (playwright, pywinauto) are missing in minimal installations.
def _load_adapters() -> Dict[str, Adapter]:
    adapters: Dict[str, Adapter] = {}

    # Browser automation (Playwright)
    try:
        from adapters.browser import BrowserAdapter  # type: ignore
        adapters["browser"] = BrowserAdapter()
        log_info("Browser adapter loaded", adapter="browser")
    except Exception as exc:  # pragma: no cover - optional dependency
        log_info("Browser adapter unavailable", adapter="browser", reason=str(exc))

    # Computer use (pywinauto)
    try:
        from adapters.computer import ComputerAdapter  # type: ignore
        adapters["computer"] = ComputerAdapter()
        log_info("Computer adapter loaded", adapter="computer")
    except Exception as exc:  # pragma: no cover - optional dependency
        log_info("Computer adapter unavailable", adapter="computer", reason=str(exc))

    # Scoped workspace API adapter
    try:
        from adapters.workspace import WorkspaceAdapter  # type: ignore
        adapters["workspace"] = WorkspaceAdapter()
        log_info("Workspace adapter loaded", adapter="workspace")
    except Exception as exc:  # pragma: no cover - optional dependency
        log_info("Workspace adapter unavailable", adapter="workspace", reason=str(exc))

    # Terminal / sandbox
    try:
        from adapters.sandbox import SandboxAdapter  # type: ignore
        adapters["sandbox"] = SandboxAdapter()
        adapters["terminal"] = SandboxAdapter()  # alias
        log_info("Sandbox/terminal adapter loaded", adapter="sandbox")
    except Exception as exc:  # pragma: no cover - optional dependency
        log_info("Sandbox adapter unavailable", adapter="sandbox", reason=str(exc))

    return adapters


# --- Worker -------------------------------------------------------------

class Worker:
    """Background worker that owns and executes durable agent tasks."""

    def __init__(
        self,
        db_path: Optional[Path] = None,
        worker_id: Optional[str] = None,
        poll_interval: float = 2.0,
        lease_seconds: int = 30,
        stop_event: Optional[threading.Event] = None,
    ):
        self.store = TaskStore(db_path)
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        self.poll_interval = poll_interval
        self.lease_seconds = lease_seconds
        self.stop_event = stop_event or threading.Event()
        self.adapters: Dict[str, Adapter] = {}
        self.current_task: Optional[TaskRecord] = None
        self._thread: Optional[threading.Thread] = None
        self._lease_timer: Optional[threading.Timer] = None
        self._running = False

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        self._thread = threading.current_thread()
        log_info("Worker starting", worker_id=self.worker_id, db=str(self.store.db_path))
        try:
            self.adapters = _load_adapters()
            for name, adapter in self.adapters.items():
                try:
                    adapter.initialize()
                except Exception as exc:  # pragma: no cover - adapter init failure
                    log_error("Adapter initialization failed", adapter=name, reason=str(exc))
                log_info("Adapter registered", adapter=name, available=adapter.is_available())
            self._running = True
            self._recover_interrupted()
            self._loop()
        finally:
            self._running = False
            self._cancel_lease_timer()
            self.store.close()
            log_info("Worker stopped", worker_id=self.worker_id)

    def stop(self) -> None:
        log_info("Worker stopping", worker_id=self.worker_id)
        self.stop_event.set()
        self._running = False
        self._cancel_lease_timer()
        if self.current_task is not None:
            # Mark the in-flight task as interrupted. The worker thread owns
            # final checkpointing and closes the DB after its loop exits.
            self.store.update_state(
                self.current_task.task_id, INTERRUPTED,
                current_step=self.current_task.current_step,
                event_type="worker_stopped",
                event_payload={"worker": self.worker_id},
            )
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=15)
        elif thread is None:
            self.store.close()

    def _cancel_lease_timer(self) -> None:
        if self._lease_timer is not None:
            try:
                self._lease_timer.cancel()
            except Exception:
                pass
            self._lease_timer = None

    # ------------------------------------------------------------------ #
    # Recovery
    # ------------------------------------------------------------------ #
    def _recover_interrupted(self) -> None:
        """On startup, reclaim tasks left RUNNING by a previous worker crash.

        Per the architecture doc: destructive operations must not be repeated
        after an uncertain restart. Any task whose last tool call outcome is
        unknown is flagged for the user to inspect before retrying.
        """
        orphans = self.store.find_orphaned_tasks()
        log_info("Orphaned tasks found", count=len(orphans))
        for task in orphans:
            self.store.update_state(
                task.task_id, INTERRUPTED,
                current_step=task.current_step,
                event_type="recovered_orphan",
                event_payload={
                    "previous_worker": task.worker_lease,
                    "previous_step": task.current_step,
                    "hint": "Inspect project state before resuming; uncertain side effects were not replayed.",
                },
            )
            log_info(
                "Task moved to interrupted",
                task_id=task.task_id,
                previous_worker=task.worker_lease,
            )

    # ------------------------------------------------------------------ #
    # Main loop
    # ------------------------------------------------------------------ #
    def _loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                task = self.store.claim_next_queued(
                    self.worker_id, lease_seconds=self.lease_seconds
                )
            except Exception as exc:  # pragma: no cover - defensive
                log_error("Failed to claim task", error=str(exc))
                time.sleep(self.poll_interval)
                continue

            if task is None:
                # No work available; sleep and keep the lease on nothing.
                self._cancel_lease_timer()
                self.stop_event.wait(self.poll_interval)
                continue

            self._execute_task(task)

    # ------------------------------------------------------------------ #
    # Task execution
    # ------------------------------------------------------------------ #
    def _execute_task(self, task: TaskRecord) -> None:
        self.current_task = task
        self._start_lease_renewal(task.task_id)
        try:
            log_info(
                "Executing task",
                task_id=task.task_id,
                title=task.title,
                provider=task.provider_id,
                model=task.model,
            )
            self.store.update_state(
                task.task_id, RUNNING,
                current_step=task.current_step or "starting",
                event_type="task_started",
                event_payload={"provider": task.provider_id, "model": task.model},
            )

            # The worker owns the background model → tool → model loop.
            # The browser is only responsible for handing off a checkpoint.
            self._run_agent_loop(task)

        except Exception as exc:  # pragma: no cover - defensive
            log_error("Task execution failed", task_id=task.task_id, error=str(exc))
            self.store.update_fields(task.task_id, last_error=str(exc))
            self.store.update_state(
                task.task_id, FAILED,
                current_step=task.current_step or "task failed",
                event_type="task_failed",
                event_payload={"error": str(exc)},
            )
        finally:
            self._cancel_lease_timer()
            self.store.release_lease(task.task_id, self.worker_id)
            self.current_task = None

    def _start_lease_renewal(self, task_id: str) -> None:
        def renew() -> None:
            if self.stop_event.is_set() or self.current_task is None:
                return
            if self.current_task.task_id != task_id:
                return
            try:
                ok = self.store.renew_lease(
                    task_id, self.worker_id, lease_seconds=self.lease_seconds
                )
                if not ok:
                    log_error("Lease renewal failed; task may be reassigned", task_id=task_id)
            except Exception as exc:
                log_error("Lease renewal error", task_id=task_id, error=str(exc))
            # Schedule next renewal at half the lease interval.
            if not self.stop_event.is_set() and self.current_task is not None:
                self._lease_timer = threading.Timer(
                    self.lease_seconds / 2, renew
                )
                self._lease_timer.daemon = True
                self._lease_timer.start()

        self._lease_timer = threading.Timer(self.lease_seconds / 2, renew)
        self._lease_timer.daemon = True
        self._lease_timer.start()

    def _run_agent_loop(self, task: TaskRecord) -> None:
        """Run a durable model → tool → model loop owned by the worker process."""
        from providers.credential_store import ProviderCredentialStore
        from providers.openai_compatible import OpenAICompatibleProvider, ProviderRequestError

        checkpoint = dict(task.checkpoint or {})
        history = list(checkpoint.get("history") or [])
        pending_calls = list(checkpoint.get("pending_tool_calls") or [])
        call_index = int(checkpoint.get("pending_tool_index") or 0)
        tool_calls = int(checkpoint.get("tool_calls") or 0)
        turns = int(checkpoint.get("turns") or 0)
        turn_budget = max(1, int(checkpoint.get("turn_budget") or 500))
        tool_budget = max(1, int(checkpoint.get("tool_budget") or 2000))
        permission_mode = task.permission_mode or "confirm"
        permission_workspace_id = task.permission_workspace_id
        raw_tools = checkpoint.get("tools") or []

        # The worker only advertises tools it can actually execute. In
        # particular, host command execution and the disabled sandbox are
        # never offered to the model.
        allowed_workspace = {
            "workspace_list_projects", "workspace_find_files", "workspace_search_text",
            "workspace_create_directory", "workspace_move_file", "workspace_create_project",
            "workspace_list_files", "workspace_read_file", "workspace_write_file",
            "workspace_delete_file", "workspace_stop_project", "workspace_project_status",
            "workspace_read_memory", "workspace_update_memory", "workspace_preview",
            "workspace_run_command", "workspace_start_project",
        }
        allowed_exact = {"skill_list", "skill_read", "get_current_datetime", "background_task_list"}
        tools = []
        for item in raw_tools:
            function = item.get("function", {}) if isinstance(item, dict) else {}
            name = function.get("name") if isinstance(function, dict) else None
            if name in allowed_exact or name in allowed_workspace or (isinstance(name, str) and (name.startswith("browser_") or name.startswith("computer_"))):
                tools.append(item)

        if not task.provider_id or not task.model:
            raise RuntimeError("This background task has no saved provider/model. Save a provider in the encrypted Windows vault and start the task again.")

        provider_config = ProviderCredentialStore().get(task.provider_id)
        provider = OpenAICompatibleProvider(provider_config)

        def save(reason: str) -> None:
            nonlocal checkpoint
            checkpoint = {
                **checkpoint,
                "history": history,
                "pending_tool_calls": pending_calls,
                "pending_tool_index": call_index,
                "tool_calls": tool_calls,
                "turns": turns,
                "turn_budget": turn_budget,
                "tool_budget": tool_budget,
                "tools": raw_tools,
                "last_checkpoint_reason": reason,
                "last_checkpoint_at": time.time(),
            }
            self.store.update_fields(
                task.task_id,
                checkpoint=checkpoint,
                event_type="checkpoint_saved",
                event_payload={"reason": reason, "call_index": call_index, "tool_calls": tool_calls, "turns": turns},
            )

        empty_responses = int(checkpoint.get("empty_responses") or 0)
        while True:
            if self.stop_event.is_set():
                save("worker_stopped")
                self.store.update_state(task.task_id, INTERRUPTED, current_step="worker stopped", event_type="worker_stopped_during_task")
                return

            refreshed = self.store.get_task(task.task_id)
            if refreshed is None:
                return
            if refreshed.state in (CANCELLED, PAUSED, INTERRUPTED, FAILED, COMPLETED):
                save("task_state_changed")
                return
            task = refreshed

            if task.deadline and time.time() >= task.deadline:
                save("deadline_reached")
                self.store.update_state(task.task_id, PAUSED, current_step="run window expired", event_type="deadline_reached")
                return

            if turns >= turn_budget:
                save("turn_budget_reached")
                self.store.update_state(task.task_id, PAUSED, current_step="model turn budget reached", event_type="budget_reached", event_payload={"turns": turns})
                return
            if tool_calls >= tool_budget:
                save("tool_budget_reached")
                self.store.update_state(task.task_id, PAUSED, current_step="tool-call budget reached", event_type="budget_reached", event_payload={"tool_calls": tool_calls})
                return

            # Execute the model's pending tool calls in order.
            while call_index < len(pending_calls):
                if self.stop_event.is_set():
                    save("worker_stopped")
                    self.store.update_state(task.task_id, INTERRUPTED, current_step="worker stopped", event_type="worker_stopped_during_task")
                    return
                call = pending_calls[call_index]
                function = call.get("function", {}) if isinstance(call, dict) else {}
                name = function.get("name", "unknown_tool")
                args_raw = function.get("arguments", "{}")
                try:
                    args = json.loads(args_raw) if isinstance(args_raw, str) else args_raw
                    if not isinstance(args, dict):
                        raise ValueError("Tool arguments must be a JSON object.")
                except (json.JSONDecodeError, ValueError):
                    call_id = call.get("id") or f"worker-tool-{turns}-{call_index}"
                    history.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": "Tool error: arguments must be a valid JSON object."})
                    call_index += 1
                    save("invalid_tool_arguments")
                    continue

                call_id = call.get("id") or f"worker-tool-{turns}-{call_index}"
                available_names = {
                    (entry.get("function") or {}).get("name")
                    for entry in tools if isinstance(entry, dict)
                }
                if name not in available_names:
                    history.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": "Tool unavailable in the local background runtime: " + str(name)})
                    call_index += 1
                    save("unsupported_tool")
                    continue

                existing = self.store.get_tool_call(call_id)
                if existing is not None and existing.get("status") == "completed":
                    history.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": existing.get("result", "")})
                    call_index += 1
                    save("replayed_completed_tool")
                    continue

                self.store.record_tool_call(
                    task.task_id, call_id, name,
                    intent=json.dumps(args, ensure_ascii=False),
                    idempotency_key=f"{task.task_id}|{call_id}|{name}|{args_raw}",
                )

                if self._tool_needs_approval(name, args, permission_mode, permission_workspace_id):
                    save("waiting_for_approval")
                    self.store.update_state(
                        task.task_id, WAITING_FOR_APPROVAL,
                        current_step=f"awaiting approval: {name}",
                        event_type="waiting_for_approval",
                        event_payload={"tool": name, "call_id": call_id, "args": args},
                    )
                    self._wait_for_approval(task, call_id, call_index)
                    refreshed = self.store.get_task(task.task_id)
                    if refreshed is None or refreshed.state != RUNNING:
                        return
                    task = refreshed

                log_info("Executing background tool", task_id=task.task_id, call_id=call_id, name=name)
                result = self._execute_tool(task, name, args)
                tool_calls += 1
                output = (result.output or result.error or "")[:12000]
                self.store.complete_tool_call(call_id, status="completed" if result.ok else "failed", result=output)
                history.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": output})
                call_index += 1
                save("tool_completed" if result.ok else "tool_failed")

                if result.should_stop:
                    self.store.update_state(task.task_id, PAUSED, current_step=f"tool requested stop: {name}", event_type="tool_requested_stop")
                    return

            pending_calls = []
            call_index = 0
            save("all_tools_completed")

            # Request the next model turn. The worker, not the browser tab,
            # owns this request and the continuation of the task.
            message = None
            last_error = None
            for attempt in range(3):
                if self.stop_event.is_set():
                    break
                try:
                    message = provider.chat(model=task.model, messages=history, tools=tools or None)
                    break
                except ProviderRequestError as exc:
                    last_error = exc
                    if not exc.retryable or attempt == 2:
                        break
                    time.sleep(min(2 ** attempt, 4))
            if message is None:
                error = str(last_error or "Provider request was interrupted.")
                save("provider_error")
                self.store.update_fields(task.task_id, last_error=error)
                self.store.update_state(
                    task.task_id, FAILED,
                    current_step="provider request failed",
                    event_type="provider_request_failed",
                    event_payload={"error": error},
                )
                return

            history.append(message)
            turns += 1
            message_calls = message.get("tool_calls") if isinstance(message, dict) else None
            if isinstance(message_calls, list) and message_calls:
                pending_calls = message_calls
                call_index = 0
                save("model_requested_tools")
                continue

            content = message.get("content") if isinstance(message, dict) else ""
            if isinstance(content, list):
                content = "\\n".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
            final_text = str(content or "").strip()
            if final_text:
                checkpoint["final_response"] = final_text[:50000]
                save("completed")
                self.store.update_state(
                    task.task_id, COMPLETED,
                    current_step="completed",
                    event_type="task_completed",
                    event_payload={"turns": turns, "tool_calls": tool_calls, "response_preview": final_text[:500]},
                )
                log_info("Autonomous task completed", task_id=task.task_id, turns=turns, tool_calls=tool_calls)
                return

            empty_responses += 1
            checkpoint["empty_responses"] = empty_responses
            if empty_responses >= 2:
                save("empty_model_response")
                self.store.update_fields(task.task_id, last_error="Provider returned two empty assistant responses.")
                self.store.update_state(task.task_id, FAILED, current_step="provider returned empty responses", event_type="empty_model_response")
                return
            history.append({"role": "user", "content": "Continue the original task. Your previous response was empty and contained no tool calls. Use the available tools or explain what is blocking completion."})
            save("recover_empty_response")

    def _wait_for_approval(
        self, task: TaskRecord, call_id: str, call_index: int
    ) -> None:
        """Block until the task is approved/resumed or cancelled/paused.

        Polls the store; the external approval API changes state back to
        RUNNING (approved) or to CANCELLED/PAUSED (declined).
        """
        while not self.stop_event.is_set():
            refreshed = self.store.get_task(task.task_id)
            if refreshed is None:
                return
            if refreshed.state == RUNNING:
                # Approved; continue execution with the refreshed task.
                return
            if refreshed.state in (CANCELLED, PAUSED, INTERRUPTED, FAILED, COMPLETED):
                return
            if refreshed.state == WAITING_FOR_APPROVAL:
                time.sleep(1.0)
                continue
            # Any other state: stop waiting.
            return

    # ------------------------------------------------------------------ #
    # Checkpoint persistence
    # ------------------------------------------------------------------ #
    def _save_checkpoint(
        self,
        task: TaskRecord,
        history: List[Dict[str, Any]],
        pending_calls: List[Dict[str, Any]],
        call_index: int,
        tool_calls: int,
        turns: int,
        reason: str,
    ) -> None:
        checkpoint = {
            "history": history,
            "pending_tool_calls": pending_calls,
            "pending_tool_index": call_index,
            "tool_calls": tool_calls,
            "turns": turns,
            "turn_budget": task.checkpoint.get("turn_budget", 500) if task.checkpoint else 500,
            "tool_budget": task.checkpoint.get("tool_budget", 2000) if task.checkpoint else 2000,
            "tools": task.checkpoint.get("tools", []) if task.checkpoint else [],
            "last_checkpoint_reason": reason,
            "last_checkpoint_at": time.time(),
        }
        self.store.update_fields(
            task.task_id,
            checkpoint=checkpoint,
            event_type="checkpoint_saved",
            event_payload={"reason": reason, "call_index": call_index, "tool_calls": tool_calls, "turns": turns},
        )

    # ------------------------------------------------------------------ #
    # Tool dispatch
    # ------------------------------------------------------------------ #
    def _tool_needs_approval(
        self, name: str, args: Dict[str, Any], permission_mode: str,
        permission_workspace_id: Optional[str]
    ) -> bool:
        """Decide whether a tool call requires explicit user approval.

        Destructive or side-effecting operations always need approval unless
        the task is in trusted mode for the matching workspace.
        """
        destructive_prefixes = ("workspace_delete_file", "workspace_move_file", "workspace_run_command",
                                "workspace_start_project", "browser_download", "computer_",
                                "sandbox_", "terminal_")
        if not any(name.startswith(p) for p in destructive_prefixes):
            return False
        if permission_mode == "trusted" and permission_workspace_id:
            # Trusted mode only skips approval for the workspace selected when
            # the task began; never for system-wide operations.
            if name.startswith("workspace_") and args.get("project") == permission_workspace_id:
                # Still require approval for destructive file ops even in trusted
                # mode unless explicitly opted in. Conservative default: require.
                if name in ("workspace_delete_file", "workspace_run_command"):
                    return True
                return False
        return True

    def _execute_tool(
        self, task: TaskRecord, name: str, args: Dict[str, Any]
    ) -> "AdapterResult":
        """Route a tool call to the correct adapter."""
        # Browser tools
        if name.startswith("browser_"):
            return self._run_adapter("browser", task, name, args)
        if name.startswith("workspace_"):
            return self._run_adapter("workspace", task, name, args)
        if name == "skill_list":
            try:
                from server import list_available_skills
                return AdapterResult(ok=True, output=json.dumps(list_available_skills(), ensure_ascii=False))
            except Exception as exc:
                return AdapterResult(ok=False, error="Could not load local skills: " + str(exc))
        if name == "skill_read":
            try:
                from server import read_available_skill
                return AdapterResult(ok=True, output=read_available_skill(str(args.get("id", ""))))
            except Exception as exc:
                return AdapterResult(ok=False, error="Could not read requested skill: " + str(exc))
        if name == "get_current_datetime":
            from datetime import datetime
            return AdapterResult(ok=True, output=datetime.now().astimezone().isoformat())
        # Computer tools
        if name.startswith("computer_"):
            return self._run_adapter("computer", task, name, args)
        # Sandbox/terminal tools
        if name.startswith("sandbox_") or name.startswith("terminal_"):
            return self._run_adapter("sandbox", task, name, args)
        # Background task management tools
        if name.startswith("background_task_"):
            return self._handle_background_task_tool(name, args)
        # Fallback: unknown tool
        return AdapterResult(
            ok=False,
            error=f"Unknown tool: {name}",
        )

    def _run_adapter(
        self, adapter_name: str, task: TaskRecord, name: str, args: Dict[str, Any]
    ) -> "AdapterResult":
        adapter = self.adapters.get(adapter_name)
        if adapter is None:
            return AdapterResult(
                ok=False,
                error=f"Adapter '{adapter_name}' is not available.",
            )
        if not adapter.is_available():
            return AdapterResult(
                ok=False,
                error=f"Adapter '{adapter_name}' is not available on this system.",
            )
        try:
            return adapter.execute(task, name, args)
        except Exception as exc:
            log_error("Adapter execution failed", adapter=adapter_name, tool=name, error=str(exc))
            return AdapterResult(ok=False, error=str(exc))

    def _handle_background_task_tool(
        self, name: str, args: Dict[str, Any]
    ) -> "AdapterResult":
        """Handle background_task_* tool calls from within a running task."""
        # These are management operations; delegate to the store directly.
        if name == "background_task_list":
            tasks = self.store.list_tasks(limit=50)
            return AdapterResult(
                ok=True,
                output=json.dumps([{
                    "task_id": t.task_id,
                    "title": t.title,
                    "state": t.state,
                    "created_at": t.created_at,
                } for t in tasks], ensure_ascii=False),
            )
        return AdapterResult(ok=False, error=f"Unknown background task tool: {name}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Vibe Calling Windows Agent Runtime v2 worker")
    parser.add_argument("--db", type=Path, default=None, help="Path to SQLite task database")
    parser.add_argument("--pid-file", type=Path, default=None, help="Optional file used by the Windows launcher to track this worker")
    parser.add_argument("--worker-id", type=str, default=None, help="Unique worker identifier")
    parser.add_argument("--poll-interval", type=float, default=2.0, help="Seconds between task polls")
    parser.add_argument("--lease-seconds", type=int, default=30, help="Worker lease duration in seconds")
    parser.add_argument("--once", action="store_true", help="Execute one task then exit (for testing)")
    args = parser.parse_args()

    pid_file = args.pid_file
    if pid_file is not None and not args.once:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        temporary_pid_file = pid_file.with_suffix(pid_file.suffix + ".tmp")
        temporary_pid_file.write_text(str(os.getpid()), encoding="ascii")
        temporary_pid_file.replace(pid_file)

    stop_event = threading.Event()

    def handle_signal(signum, frame):  # pragma: no cover - Windows signals
        log_info("Received signal", signal=signum)
        stop_event.set()

    signal.signal(signal.SIGINT, handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle_signal)

    worker = Worker(
        db_path=args.db,
        worker_id=args.worker_id,
        poll_interval=args.poll_interval,
        lease_seconds=args.lease_seconds,
        stop_event=stop_event,
    )

    if args.once:
        # Run a single cycle for testing.
        worker.adapters = _load_adapters()
        worker._recover_interrupted()
        task = worker.store.claim_next_queued(
            worker.worker_id, lease_seconds=worker.lease_seconds
        )
        if task is not None:
            worker._execute_task(task)
        worker.store.close()
        return 0

    try:
        worker.start()
    except KeyboardInterrupt:
        pass
    finally:
        worker.stop()
        if pid_file is not None:
            try:
                if pid_file.is_file() and pid_file.read_text(encoding="ascii").strip() == str(os.getpid()):
                    pid_file.unlink()
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

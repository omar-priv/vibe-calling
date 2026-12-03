import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from worker.task_store import TaskStore
from worker.task_state import TaskRecord, RUNNING, COMPLETED
from worker.worker import AdapterResult, Worker


class FakeVault:
    def get(self, provider_id):
        return {
            "id": provider_id,
            "base_url": "https://provider.example/v1",
            "api_key": "test-key",
            "model": "test-model",
        }


class FakeProvider:
    calls = 0

    def __init__(self, config):
        self.config = config

    def chat(self, *, model, messages, tools=None):
        type(self).calls += 1
        if type(self).calls == 1:
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call-write-1",
                    "type": "function",
                    "function": {
                        "name": "workspace_write_file",
                        "arguments": json.dumps({"project": "demo", "path": "hello.txt", "content": "hello"}),
                    },
                }],
            }
        return {"role": "assistant", "content": "The file was created and verified."}


class FakeWorkspaceAdapter:
    def is_available(self):
        return True

    def execute(self, task, tool_name, args):
        self.last_call = (tool_name, args)
        return AdapterResult(ok=True, output="Saved hello.txt (5 bytes).")


class AutonomousWorkerLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "tasks.db"
        self.store = TaskStore(self.db_path)
        self.worker = Worker(db_path=self.db_path, worker_id="test-worker")
        self.adapter = FakeWorkspaceAdapter()
        self.worker.adapters = {"workspace": self.adapter}
        FakeProvider.calls = 0

    def tearDown(self):
        try:
            self.worker.store.close()
        except Exception:
            pass
        try:
            self.store.close()
        except Exception:
            pass
        self.temp.cleanup()

    def test_worker_runs_multiple_model_turns_and_tool_calls_without_ui(self):
        tool_schema = [{
            "type": "function",
            "function": {
                "name": "workspace_write_file",
                "description": "Write a file inside the selected workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "project": {"type": "string"},
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["project", "path", "content"],
                },
            },
        }]
        record = TaskRecord(
            task_id="autonomous-test",
            conversation_id="conversation-test",
            workspace_id="demo",
            title="Create a file",
            state=RUNNING,
            provider_id="test-provider",
            model="test-model",
            checkpoint={
                "history": [
                    {"role": "system", "content": "Use tools to complete the task."},
                    {"role": "user", "content": "Create hello.txt with hello."},
                ],
                "tools": tool_schema,
                "pending_tool_calls": [],
                "pending_tool_index": 0,
                "turns": 0,
                "tool_calls": 0,
                "turn_budget": 10,
                "tool_budget": 10,
            },
        )
        self.store.create_task(record)

        with patch("providers.credential_store.ProviderCredentialStore", FakeVault), patch(
            "providers.openai_compatible.OpenAICompatibleProvider", FakeProvider
        ):
            self.worker._run_agent_loop(record)

        completed = self.store.get_task("autonomous-test")
        self.assertEqual(completed.state, COMPLETED)
        self.assertEqual(FakeProvider.calls, 2)
        self.assertEqual(self.adapter.last_call[0], "workspace_write_file")
        self.assertEqual(completed.checkpoint["final_response"], "The file was created and verified.")
        self.assertEqual(completed.checkpoint["turns"], 2)
        self.assertEqual(completed.checkpoint["tool_calls"], 1)
        self.assertTrue(any(item.get("role") == "tool" for item in completed.checkpoint["history"]))


if __name__ == "__main__":
    unittest.main()

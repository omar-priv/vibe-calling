# Full Autonomous Local Agent — Architecture and Build Plan

Status: implementation plan for `feat/full-autonomous-local-agent`.
Baseline: `fix/windows-runtime-startup-and-safety` at `5267c819351114c9a55202ef40c2e0058d258d69`.
This document is a plan, not evidence that the planned capabilities are implemented.

## Product contract

- One local-first agent with a Web UI and a lightweight Windows desktop shell.
- All execution stays on the user's Windows machine. The model API is remote only when the user configures a provider.
- Provider integrations are adapters. The core agent must not depend on OpenAI, Gemini, Anthropic, NVIDIA, or any one vendor.
- Long-running tasks continue when the UI closes, survive worker restarts, and recover from reboot/logon using durable checkpoints.
- The user can inspect, pause, resume, cancel, approve, and emergency-stop work.
- Do not describe the product as fully autonomous until the worker itself performs repeated model → tool → model turns without a browser tab.
- Never silently downgrade a failed sandbox to normal-user command execution.

## Existing baseline audit

The selected baseline already contains:
- Existing HTML/CSS/JS chat UI and Python loopback server.
- OpenAI-compatible provider configuration in the browser.
- Agent loop in `app.js`, but it currently runs in the browser tab.
- SQLite task store, task states, leases, event log, checkpoints, and recovery code.
- A worker process, Playwright browser adapter, and pywinauto desktop adapter.
- A disabled sandbox placeholder that correctly refuses to claim OS isolation.
- Windows launch and Task Scheduler scripts.

Critical gaps:
1. `worker/worker.py::_run_agent_loop` only executes pending tool calls from a checkpoint. It does not call a model to request the next turn.
2. Provider credentials are currently kept in browser local storage and are sent through `/api/proxy`; the worker cannot safely use them after the UI closes.
3. The durable worker currently routes browser/computer/sandbox tools, not the complete coding/workspace tool catalog.
4. There is no verified OS-enforced sandbox. Keep command execution unavailable in the agent worker until isolation tests pass.
5. The current local API uses Host/Origin checks but needs a per-install secret/token and stricter local-origin authentication before enabling unattended background work.
6. The existing Windows runtime branch has an open PR (#15); work must continue on an isolated feature branch and must not alter `main` or merge that PR implicitly.

## Target process architecture

```text
Web UI / Windows Desktop Shell
          |
          | authenticated loopback HTTP + SSE
          v
Local API (127.0.0.1 only)
  - UI/session authentication
  - provider and model management
  - task lifecycle and approvals
  - task/event streaming
          |
          +--------------------+
          |                    |
          v                    v
Provider Vault             SQLite Task Store
(DPAPI on Windows)         WAL + migrations + leases
          |                    |
          +---------+----------+
                    |
                    v
          Background Agent Worker
          - planner / model loop
          - context and history compaction
          - tool registry and dispatch
          - retry/backoff and budgets
          - checkpoints before/after side effects
          - cancellation and deadline handling
                    |
          +---------+------------------+
          |              |             |
          v              v             v
    Workspace Tools   Playwright    pywinauto
    (scoped files)    Browser       Desktop UI
          |
          v
    OS-Isolated Command Runtime
    (unavailable until AppContainer/restricted-token
     + filesystem/network/process tests pass)
```

## Provider contract

Define a provider-neutral interface with:
- `provider_id`, display name, HTTPS base URL (or loopback-only HTTP for local models), model ID, API key, optional custom header.
- Chat completions with tool calling; streaming is optional for the first background-worker release.
- Provider capability metadata: tool calls, vision, streaming, context window when known.
- Normalized errors, retryability, rate-limit handling, and bounded request timeouts.

Initial compatibility target: OpenAI-compatible `POST /chat/completions`. This covers many providers but does not imply that every provider's tool-call format or features are identical. Add explicit adapters for non-compatible APIs (Anthropic Messages, native Gemini) later.

Credential handling:
- The UI submits provider credentials to the local API only when the user saves or updates a provider.
- On Windows, encrypt API keys with Windows DPAPI for the current user; store only ciphertext in the local provider vault.
- Never write plaintext keys to SQLite task checkpoints, logs, workspace files, or error messages.
- On non-Windows development/CI, use an injected test vault; do not silently persist plaintext credentials.
- Task records store provider ID/model/config version, not API keys.

## Agent loop contract

For each task:
1. Load the provider configuration and validated model/tool schema snapshot.
2. Load the durable conversation history and relevant skill/workspace context.
3. Call the model.
4. Validate every tool name and argument against the registered tool schema.
5. Apply permission policy before every side effect.
6. Persist tool intent before execution and result after execution.
7. Append the result to history and checkpoint.
8. Continue model turns until completion, cancellation, approval wait, deadline, repeated failure, or configured budget.
9. Emit structured events for planning, model turns, tool start/result, checkpoint, approval, warning, and completion.
10. Compact history without losing the original task objective, key decisions, or unresolved items.

Required controls:
- Per-task turn, tool-call, token, wall-clock, and retry budgets.
- Duplicate-call protection and safe recovery for uncertain side effects.
- User-visible task log and a global stop control.
- Approval required for deletion, moving files, arbitrary command execution, account actions, purchases, publishing, and sending messages.
- Untrusted web pages, files, and tool output are data, never agent instructions.

## Tool registry

Use one backend-owned registry as the source of truth. Each tool definition includes:
- Stable name and version.
- JSON Schema arguments.
- Adapter/handler.
- Permission class (read-only, workspace-write, external-side-effect, system-control).
- Timeout and output-size limits.
- Audit metadata.

Initial worker tools:
- Workspace: list projects/files, read/search files, create/write files within an explicitly selected workspace, project memory read/write.
- Browser: launch, navigate, inspect, click, fill/type, screenshot, tab management, bounded uploads/downloads.
- Computer: inspect windows/UIA elements, click/type/hotkey, screenshot, emergency stop.
- Skills: list/read installed skills.
- Research: web search/open with URL validation.
- Background tasks: list/status/pause/resume/cancel/approve.
- MCP: separate connector adapter; writes remain approval-gated.

The existing front-end tool schema can be used as an interim compatibility snapshot, but the backend registry becomes authoritative to avoid browser/worker drift.

## UI and desktop delivery

- Preserve the existing UI and its visual identity; improve the task/activity views rather than replacing the chat.
- Web UI talks only to the authenticated local API.
- Desktop shell is a lightweight WebView2 wrapper around the same local UI; it must not duplicate agent logic.
- The local API and worker are shared by browser and desktop clients.
- Provide install/start/stop/status/logs/uninstall and update-safe packaging.
- Hosted edition remains isolated and must never import or invoke Windows worker, desktop, or local filesystem capabilities.

## Sandbox decision

The current sandbox adapter is correctly disabled. Do not enable arbitrary command execution merely to satisfy feature parity. The worker may use the existing allowlisted workspace command runner or start a registered project only after explicit approval; these actions run with the signed-in user’s normal Windows permissions and are not a sandbox.
Evaluate Windows AppContainer and/or restricted-token execution with:
- Explicit workspace ACLs/mounts.
- Network deny-by-default enforced outside the Python process.
- Process-tree containment and cleanup.
- CPU, memory, output, and wall-clock limits.
- Reparse-point/junction and TOCTOU tests.
- Negative tests proving access to user secrets and paths outside the workspace is denied.

If this cannot be verified on supported Windows 10/11 machines, ship the coding agent with file operations and approved, clearly labeled host commands disabled by default; report sandboxed execution as unavailable.

## Build phases and acceptance gates

### Phase 0 — Protect and baseline
- Work only on `feat/full-autonomous-local-agent`.
- Preserve the current main branch and the open Windows runtime PR.
- Run the existing Python/JavaScript test suite and Windows CI baseline.
- Record current test results before changing behavior.

### Phase 1 — Durable provider and model engine
- Add DPAPI-backed provider vault and provider CRUD/status API.
- Add provider-neutral OpenAI-compatible chat adapter.
- Add backend-owned tool registry and schema validation.
- Implement the worker's repeated model → tool → model loop.
- Add tests for model completion, tool calls, retries, provider failures, checkpoint/resume, and secret redaction.

Acceptance: with a fake provider, a task completes multiple model turns and tool calls entirely in the worker after every browser tab is closed. No plaintext credential appears in the database or logs.

### Phase 2 — Durable workspace and tools
- Move workspace file operations needed by coding tasks behind worker-callable scoped handlers.
- Add skills and research handlers.
- Add structured task events and reconnectable SSE.
- Test path traversal, symlink/junction escapes, oversized output, tool schema violations, and interrupted side effects.

Acceptance: a background task can inspect, edit, and test a selected project without browser-tab execution; all actions are auditable and recoverable.

### Phase 3 — Browser and desktop reliability
- Integrate existing Playwright and pywinauto adapters into the worker's stable execution threads.
- Add interactive permission prompts, emergency stop, visible activity indicator, and Windows 10/11 smoke tests.
- Validate Task Scheduler restart and user-session constraints.

Acceptance: close/reopen UI, kill/restart worker, and reboot/logon recovery tests pass without duplicate side effects.

### Phase 4 — Windows desktop shell and packaging
- Add lightweight WebView2 desktop wrapper around the same local API/UI.
- Package runtime dependencies and browser install steps.
- Add upgrade/uninstall and preserve user data.
- Verify Windows 10 compatibility and resource use on low-memory machines.

Acceptance: Web and Desktop clients control the same tasks and provider configuration; no duplicate runtime is started.

### Phase 5 — OS sandbox (separate release gate)
- Implement and independently test native Windows isolation.
- Do not advertise this capability before all security acceptance tests pass.

### Phase 6 — Release
- Run Ubuntu and Windows CI, provider contract tests, security tests, and manual Windows smoke tests.
- Publish a versioned ZIP/installer only after the above gates pass.
- Update README and capability matrix to distinguish implemented, tested, and unavailable features.

## Non-goals for the first stable release

- Training or fine-tuning models.
- Guaranteeing zero-cost provider inference; the user supplies provider credentials and pays/uses provider quotas.
- Running while Windows is powered off or the user is logged out. Tasks persist and resume after the next user logon.
- Claiming that browser automation or a command allowlist is an OS sandbox.


## Implementation snapshot — 2026-12-03

This snapshot describes code currently present on `feat/full-autonomous-local-agent`; it is not a release certification.

Implemented in this branch:
- Isolated feature branch based on the Windows runtime safety fix; `main` is unchanged.
- Per-user Windows DPAPI provider vault, provider save/list/delete API, legacy browser-key migration attempt, and provider-ID proxy lookup.
- OpenAI-compatible non-streaming chat-completions client for the background worker.
- Background worker model → tool → model loop, tool schema snapshot in task checkpoints, provider/model resolution, retries for retryable provider errors, task completion response checkpoint, and turn/tool budgets.
- Background handoff from the existing Agent UI through `background_task_create`.
- Scoped workspace adapter for file/project/memory tools. Browser and computer adapters are reused by the worker.
- Worker-side tool filtering: unsupported tools, arbitrary host commands, and disabled sandbox tools are not offered to the background model.
- Tests added for encrypted provider storage and a multi-turn fake-provider worker loop.

Not yet complete or release-verified:
- GitHub Actions passed on branch commit `af29b8c`: Linux workspace tests and Windows tests (including DPAPI round-trip, launcher smoke test, and Python compilation).
- Manual testing on the user’s Windows 10 machine is still required for Playwright, pywinauto, WebView2 rendering, worker startup/recovery, and closing/reopening the UI during a running task. CI validates DPAPI and the server launcher but does not exercise the user’s installed desktop automation environment.
- A thin optional pywebview/WebView2 desktop shell now reuses the same local server and worker; packaging and real Windows UI validation remain.
- Research and remote MCP tools are not yet registered in the background worker.
- A real Windows OS-enforced sandbox is still unavailable; arbitrary commands remain disabled. The limited workspace command allowlist and registered project start actions require approval and execute under the normal user account.
- Background task activity/status UI is still limited; task APIs and model-callable task listing exist, but a complete task dashboard and reconnectable SSE stream remain future work.

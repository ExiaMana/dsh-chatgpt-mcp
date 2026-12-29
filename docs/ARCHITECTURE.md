# Architecture

```text
DSH agent
  │  run_code / tool call
  ▼
@deepseek-ai/dsh-mcp-client  (stdio JSON-RPC)
  │  newline-delimited JSON
  ▼
mcp/server.py  ────────────────► chatgui.py ── CDP(9222) ──► ChatGPT desktop renderer
  │  ├─ chat_follow.py   (WindowQueue / Monitor / rollout reader)
  │  ├─ chat_workspace.py (project matching + landing verification)
  │  └─ tools: status, list, workspace, new_chat, send, ...
  │
  ├─ question_bridge.mjs       (DSH plugin: userQuestions ↔ ChatGPT question cards)
  ├─ workspace_bridge.mjs      (DSH plugin: inject caller working dir per agent)
  ├─ question_card.js / project_setup.js  (scripts evaluated inside the renderer via CDP)
  └─ bind.py                   (local thread binding notes for DSH sessions)
```

## Request path

1. DSH host spawns `python server.py` over stdio (`@deepseek-ai/dsh-mcp-client`, `serverName: chatgpt`).
2. `server.py` answers `initialize` / `tools/list` / `tools/call` (hand-written JSON-RPC, no MCP SDK dependency).
3. Tool handlers call a fresh `ScheduledGUI(PORT)` per call (`chatgui.ChatGUI`) and a process-wide `monitor` (`chat_follow.Monitor`).
4. `chatgui.py` talks to `http://localhost:9222/json/list` directly, checks for one packaged app and matching loopback WebSocket, validates desktop DOM markers, and evaluates JavaScript in the renderer (`Runtime.evaluate`).
5. DSH loads the two DSH plugins (`question_bridge.mjs`, `workspace_bridge.mjs`) from the extension directory. they wrap `tools/post-execute` / `workspace`+`new_chat` per DSH agent.

## Scheduling model

`chat_follow.WindowQueue` is a FIFO queue keyed by thread ident. It is re-entrant, so a composite operation (e.g. open → click → verify) keeps its turn without releasing the lock.

- On Windows the outermost queue entry also acquires a session-local named mutex scoped to the CDP port. Cooperating servers serialize mutations. FIFO fairness is local to one process.
- Waiting (`wait`, `follow`, `reply`, long `send`) polls `Monitor` outside the queue, so other sessions can still use the window.
- `Monitor.indicators()` shares one sidebar snapshot across waiters (0.15 s freshness).
- `Monitor.snapshot()` prefers local rollout evidence (read-only SQLite lookup → rollout jsonl backwards scan) over the active GUI state.
- A waiter pins the first eligible `turnId`. The previous turn stays excluded even after the 10 second starting window expires. A later distinct turn yields `superseded`.

## Data sources (read-only)

- `<CODEX_HOME>/state_*.sqlite` → `threads` (rollout_path, cwd).
- `<CODEX_HOME>/sessions/.../rollout-*.jsonl` → `task_started` / `task_complete` / `turn_aborted` events, `turn_context` for model/effort.
- `<CODEX_HOME>/.codex-global-state.sqlite` → settings `local-projects`, `thread-project-assignments`.
- `<CODEX_HOME>/models_cache.json` → per-model supported reasoning efforts.
- DSH working directory → injected per agent by `workspace_bridge.mjs`.

## Workspace routing

1. `workspace_bridge.withWorkspace` fills `workspacePath` from the calling agent session when project is omitted. For remote or unknown sessions it replaces any guessed path with an empty string.
2. `chat_workspace.catalog` reads desktop project rows and their verified `rootPaths`.
3. `chat_workspace.resolve` only binds a directory on realpath identity. explicit project name/id/path wins, ambiguity asks the user.
4. `chat_workspace.route(..., create=True)` optionally runs `project_setup.js` to add the local folder in the Add Project dialog. only a confirmed local source path and name is submitted.
5. After `new_chat`, `landing()` checks the desktop thread assignment and (for implicit or explicit folder matches) `threads.cwd` to return `confirmed` / `mismatch` / `pending`. The server tells the caller not to resend on mismatch.

## Question relay

`question_card.js` is evaluated for every `indicators()` call and returns only fields needed by the host: `indicator`, `inputCard`, `askUserQuestion`, `questionId` etc. `question_bridge.mjs` listens on `tools/post-execute`: when a MCP result has `relay: chatgpt.input.v1`, it calls `ctx.userQuestions.ask` with the original question / option labels, then sets `relayState` and `userAnswer`. Answers are passed back with the original thread + questionId. Source ids are checked against the current card. stale ids are refused (`reason: stale`).

Direct calls and nested calls from `run_code` use the same post-execute hook. Within each DSH agent, the first valid thread owns its question ID. A different thread cannot reuse that ID to trigger a second prompt or acknowledge the first one. The plugin only records delivery after a separate `answer` result reports both `acted` and `cleared`. The acknowledgement is based on UI state. A timeout or a view switch requires inspection. Only IDs and delivery states are retained in memory by the plugin.

## Trust boundary

The bridges check the caller again after asynchronous operations. Only a single completed workspace choice for the current question can authorize a retry. A pending choice must be left open. When present, the agent's session identity scopes question delivery and acknowledgements.

The Windows launcher verifies pwsh 7 or later before dispatch. The installer's `-Hotfix` mode requires unchanged profile registrations and replaces files individually. It does not reload modules already resident in either host.

The installation script writes the selected profile and files and creates backups. The two plugins write health markers. The binding helper and fallback scripts also create local state. UI actions can create projects and change chats. A local CDP endpoint grants control of an authenticated desktop. The queue coordinates actions but provides no account or tenant isolation.

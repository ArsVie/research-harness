# Architecture & Runtime Specification

This document specifies the data shapes, module interfaces, tool contracts, and runtime invariants for Research Harness's multi-agent orchestration architecture.

## Non-Negotiable Invariants
1. **Zero modes:** The user ONLY talks to the streaming Orchestrator Agent. No `task|question|change|approve` mode selector.
2. **One hashing site:** NEVER import `hashlib` anywhere outside `src/harness/experiments/hashing.py`.
3. **Single-agent `prd_spec`:** `parallel_allowed=False` + `asyncio.Lock`. One thread owns `prd.md` -> spikes -> `spec.md`.
4. **Parallelism with safety:** Multiple `spawn_expert` tool calls in one Orchestrator turn execute concurrently via `asyncio.gather` when `parallel_allowed=True`. Parallel `implementation` workers MUST declare disjoint `owned_files`; overlaps are rejected up front.
5. **Per-stage audit gate (deterministic FIRST):** `audit_stage(stage)` runs deterministic rules first (0 LLM tokens). Only when deterministic rules pass does the independent fresh-context read-only Auditor LLM run.
6. **Auditor writes `fix_prompt`; Orchestrator dispatches:** Auditor NEVER messages producers directly. Orchestrator decides whether to call `expert(action="message")` (local fix on existing `waiting` worker) or `expert(action="kill")` + `spawn_expert` (clean fresh context, escalated tier).
7. **Unified Pi RPC runtime + native tool calling:** Every live provider (Command Code, Anthropic, OpenAI, OpenRouter, DeepSeek, local `llama-server`, Ollama, or any custom OpenAI-compatible `--base-url`) runs through `PiRPCSession` (`--no-mcp -e pi_bridge.ts`) using native JSON-Schema tool calling and role-scoped Pi built-ins (`FakeSession` / `ReplaySession` only for offline tests and wire replay).

---

## Module Contracts

### 1. `src/harness/observability/events.py` & `inspector.py`
New standard event kinds (all existing kinds & `derive_state` keys preserved!):
- `task/create`: `data = {"id": "T1", "stage": str, "title": str, "owner": str, "status": "pending", "depends_on": list[str], "attempt": 1, "artifact": str, "notes": str}`
- `task/update`: `data = {"id": "T1", "status": str|None, "owner": str|None, "notes": str, "artifact": str|None, "attempt": int|None}`
- `board/write`: `data = {"stage": str, "section": str, "path": str, "chars": int}`
- `thread/state`: `data = {"name": str, "role": str, "state": "running"|"waiting"|"done"|"failed"|"killed", "owned_files": list[str], "task_id": str, "tier": str, "turns": int}`
- `stage/audit`: `data = {"stage": str, "deterministic_ok": bool, "ok": bool, "violations": list[str], "warnings": list[str], "fix_prompt": str}`

Pure projections exported from `events.py`:
- `derive_tasks(events: list[dict[str, Any]]) -> list[dict[str, Any]]`
- `derive_threads(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]`
- `derive_state(events)` keeps all existing keys AND adds `"tasks": derive_tasks(events)` and `"threads": derive_threads(events)`.
- `RunInspector.tasks()`, `RunInspector.threads()`, and `format_summary()` show tasks & threads when present.

### 2. `src/harness/orchestrator/tools.py` & `src/harness/runtime/pi_bridge.ts`
Native JSON-Schema tool definitions registered into Pi via `pi.registerTool(...)` over a Bearer-authenticated localhost HTTP bridge, paired with role-scoped Pi built-ins:
- **Orchestrator (7 native tools, `--no-builtin-tools`):** `spawn_expert`, `expert` (`message | kill | status`), `tasks` (`create | update | list`), `read`, `write`, `audit_stage`, `run` (`snapshot | diff | rollback | friction | new`).
- **Experts (role-scoped Pi built-ins + 2–4 custom Harness tools):**
  - `research`: Pi `read`, `ls`, `find`, `grep` (confined to `HARNESS_READ_ROOTS`) + custom `tasks`, `board`, `web`.
  - `prd_spec`: Pi `read`, `ls`, `find`, `grep` + custom `tasks`, `board`, `web`, `run_spike`.
  - `experiment`: Pi `read`, `ls`, `find`, `grep` + custom `tasks`, `board`, `run_spike`.
  - `implementation`: Pi `read`, `ls`, `find`, `grep`, `edit`, `write` (confined to `HARNESS_WORKDIR` + `HARNESS_OWNED_FILES` / `HARNESS_READ_ROOTS`) + custom `tasks`, `board`.
  - `qa`: Pi `read`, `ls`, `find`, `grep`, `bash`/`powershell` (confined reads, `--exclude-tools edit,write`) + custom `tasks`, `board`.
  - `auditor` / `friction`: `--no-builtin-tools` (read-only evaluation over supplied context).
- `pi.on("tool_call")` enforces `HARNESS_MAX_TOOL_CALLS`, `HARNESS_WORKDIR`, `HARNESS_OWNED_FILES`, and `HARNESS_READ_ROOTS`; `pi.on("tool_result")` and `format_tool_output()` attach live step/tool-call budget and elapsed-time signals.

### 3. `src/harness/orchestrator/tasks.py`
`VALID_STATUSES = frozenset({"pending", "in_progress", "blocked", "done", "failed", "stale"})`
```python
class TaskTracker:
    def __init__(self, events: EventLog) -> None: ...
    def create(self, title: str, *, stage: str, owner: str = "", depends_on: list[str] | None = None, artifact: str = "", task_id: str = "", parent_id: str | None = None) -> dict[str, Any]: ...
    def update(self, task_id: str, *, status: str | None = None, owner: str | None = None, notes: str = "", artifact: str | None = None, increment_attempt: bool = False, parent_id: str | None = None) -> dict[str, Any]: ...
    def list(self, *, stage: str | None = None, status: str | None = None) -> list[dict[str, Any]]: ...
    def format_table(self) -> str: ...
```

### 4. `src/harness/orchestrator/board.py`
Sectioned shared coordination board at `<run_dir>/board/<stage>/<section>.md`:
```python
class SharedBoard:
    def __init__(self, run_dir: Path, events: EventLog) -> None: ...
    def write(self, stage: str, section: str, content: str, *, agent: str = "", parent_id: str | None = None) -> Path: ...
    def read(self, stage: str | None = None, section: str | None = None) -> str: ...
    def list_sections(self) -> list[dict[str, Any]]: ...
```
Sanitizes `stage` and `section` to `[a-z0-9_-]` so path traversal is impossible by construction.

### 5. `src/harness/audit/rules.py` & `src/harness/audit/auditor.py`
`STAGES = ("planning", "prd", "spec", "implementation", "qa")`
- In `rules.py`:
  `check_stage_deterministic(stage: str, *, user_prompt: str, artifacts: dict[str, str], workdir: Path, known_sources: set[str] | None = None, roots: list[Path] | None = None, extracts: dict[str, str] | None = None, evidence_block: str = "") -> tuple[list[str], list[str]]`
  - Returns `(violations, warnings)`. Zero LLM calls.
  - `planning`: verbatim fidelity on `planning`, `check_source_attribution`, `UNVERIFIED:` -> warning.
  - `prd`: verbatim fidelity on `prd` (falls back to `prd_spec` if `prd` absent), requires non-empty PRD requirements/goals text, `check_source_attribution`.
  - `spec`: verbatim fidelity on `spec` (falls back to `prd_spec` if `spec` absent), requires non-empty technical spec/interface text, `check_source_attribution`.
  - `implementation`: `check_runnable_mvp(workdir, artifacts.get("implementation", ""))` + verbatim fidelity if `implementation` artifact exists.
  - `qa`: verbatim fidelity on `qa` + non-empty verification report/transcript.
- In `auditor.py`:
  - `AuditVerdict` adds `fix_prompt: str = ""` and `deterministic_ok: bool = True` (all existing fields kept!).
  - `Auditor.audit_stage(stage: str, *, user_prompt: str, artifacts: dict[str, str], workdir: Path, known_sources=None, roots=None, extracts=None, evidence_block="", source_excerpts=None, spike_summaries=None, recalled_memory="", parent_id=None) -> AuditVerdict`:
    1. Runs `check_stage_deterministic` FIRST.
    2. If violations exist: emits `audit/verdict` + `stage/audit` with `deterministic_ok=False, ok=False, fix_prompt="Fix these deterministic violations in <stage>:\n- ..."`, returns immediately (ZERO LLM tokens spent!).
    3. If deterministic passes and `settings.llm_audit` is True: invokes fresh read-only Auditor session (`tier="deep"`) seeing stage artifact + verbatim request + `evidence_block` + `spike_summaries`.
    4. Parses `PASS` / `NONE`, `WARN | <reason>`, `BLOCK | <reason> | FIX: <fix_prompt>` (plus legacy `<phase> | BLOCK|WARN | <reason>`).
    5. Emits `audit/verdict` + `stage/audit` and returns `AuditVerdict`.

### 6. `src/harness/config.py` & `src/harness/phases/base.py` (Intelligence Tiers)
- `TIERS = ("fast", "balanced", "deep")`
- `TIER_MAP` in `config.py` + `resolve_model(settings: Settings, tier: str) -> str` + `escalate_tier(tier: str) -> str` (`fast -> balanced -> deep`).
- Configurable provider, endpoint, API key, model ID, and thinking effort (`ModelSpec` / `resolve_model_spec` in `config.py`):
  - Any provider works (`command-code`, `openai`, `anthropic`, `openrouter`, `deepseek`, `google`, `local`, `ollama`, or any custom OpenAI-compatible name) with `--base-url` (`HARNESS_OPENAI_BASE_URL` / `OPENAI_BASE_URL`), `--api-key-env` (`HARNESS_OPENAI_API_KEY` / `OPENAI_API_KEY`), `--model`, and `--effort` (`HARNESS_THINKING_EFFORT` / `--tier-effort` / inline `@effort`).
  - Per-tier overrides support mixed providers via `provider::model@effort` (e.g., `--tier-model fast=local::Qwen3.6-35B-A3B --tier-model deep=openrouter::anthropic/claude-sonnet-4@high`).
- Configurable tier→model overrides: `HARNESS_TIER_FAST`, `HARNESS_TIER_BALANCED`, `HARNESS_TIER_DEEP`, `HARNESS_TIER_MODELS` (`fast=...,balanced=...,deep=...` or JSON), or CLI `--tier-model TIER=MODEL`.
- Configurable role→tier overrides: `DEFAULT_ROLE_TIERS` in `config.py`, overridable via `Settings.role_tiers`, `HARNESS_ROLE_TIERS` (`role=tier,...` or JSON), or CLI `--role-tier ROLE=TIER`.
- Default role→tier assignments (resolved via `resolve_role_tier` / `resolve_role_model`):
  - `deep`: `orchestrator`, `auditor`, `prd_spec` (`prd`/`spec`)
  - `balanced`: `implementation`, `qa`, `experiment`
  - `fast`: `research`, `friction`
- Configurable runtime budgets & timeouts in `Settings` (all overridable via `HARNESS_*` env vars and `/api/config`): `max_reruns` (`2`), `max_qa_impl_cycles` (`3`, `0` = unlimited), `max_steps` (`80`), `role_tool_budgets` (defaults: `research=25`, `prd_spec=35`, `experiment=45`, `qa=50`, `implementation=60`, `orchestrator=80`), `smoke_timeout_s` (`60.0`), `spike_timeout_s` (`20.0`), `web_timeout_s` (`15.0`), `context_window` (`128000`), `max_tokens` (`16384`).

### 7. `src/harness/orchestrator/team.py`
```python
@dataclass
class ExpertThread:
    name: str
    role: str
    state: str = "running"          # running | waiting | done | failed | killed
    session: AgentSession | None = None
    owned_files: tuple[str, ...] = ()
    task_id: str = ""
    tier: str = "balanced"
    turns: int = 0
    last_output: str = ""
    errors: list[dict[str, Any]] = field(default_factory=list)
```
`TeamManager(ctx: RunContext, board: SharedBoard, tasks: TaskTracker)`:
- `spawn(role, name, brief, *, task_id="", owned_files=None, tier=None, parent_id=None) -> dict[str, Any]`:
  - Validates `role in EXPERTS_BY_NAME`.
  - Enforces `prd_spec` `parallel_allowed=False` lock (rejects if another `prd_spec` is currently `running`).
  - Enforces disjoint `owned_files` across concurrent `implementation` threads (if >1 `implementation` worker runs at once, each must declare non-overlapping `owned_files`).
  - Always creates a **clean fresh session** (`make_session` via `ctx.session_factory`) with `resolve_role_model(ctx.settings, role, tier)`.
  - Runs with role-scoped Pi built-ins (`read`, `ls`, `find`, `grep`, `edit`, `write`, `bash`/`powershell`) + custom native tools (`tasks`, `board`, `web`, `run_spike`), bounded by `Settings.max_expert_tool_calls` and path/`owned_files` guards in `pi_bridge.ts`.
  - Keeps session alive in `waiting` state on completion (zero token cost, resumable via `message()`!).
  - Captures every exception via `capture_exception(..., cause_event_id=...)`, logs `exception` event, transitions to `failed` (never crashes Orchestrator!).
- `spawn_many(calls: list[dict[str, Any]], *, parent_id=None) -> list[dict[str, Any]]`:
  - Pre-validates no duplicate `prd_spec` and no overlapping `owned_files` across parallel `implementation` calls.
  - Executes `parallel_allowed=True` spawns concurrently with `asyncio.gather`, others sequentially.
- `message(name: str, prompt: str, *, parent_id=None) -> dict[str, Any]`:
  - If `running` -> live `steer`.
  - If `waiting` -> resumes that SAME session/context window and runs its tool loop.
  - If `killed` or missing -> returns `{"ok": False, "error": "..."}`.
- `kill(name: str, *, parent_id=None) -> dict[str, Any]`:
  - Calls `session.abort()` + `session.aclose()`, sets `state = "killed"`, emits `thread/state`.
- `status() -> dict[str, Any]` and `aclose_all() -> None`.

### 8. `src/harness/orchestrator/engine.py`
Real Streaming Orchestrator Agent (`StreamingOrchestrator`):
- **Sole zero-mode entry point:** `async def send(self, message: str, *, roots: list[Path] | None = None, auto_rerun: bool | None = None, friction_audit: bool | None = None, extracts: dict[str, str] | None = None, max_steps: int | None = None) -> AsyncIterator[dict[str, Any]]`
- Maintains ONE persistent Orchestrator `AgentSession` per run (re-initialized only on `run(action="new")`), with a minimal system prompt + 7 native Python tools: `spawn_expert`, `expert`, `tasks`, `read`, `write`, `audit_stage`, `run`.
- Multiple `spawn_expert` tool calls in the same Orchestrator turn execute in parallel (Pi runs parallel tool calls concurrently; `TeamManager.spawn` registers threads synchronously before any `await` so single-agent `prd_spec` and disjoint `owned_files` guards stay atomic).
- Emits `"rerun"` events whenever a previously failed stage is retried, tracks per-stage failure counts, and gates `requires_user_approval` on semantic failures (when `auto_rerun=False`), identical repeated signatures (`stuck`), or exceeding `Settings.max_reruns` (`exhausted`), recommending `escalate_tier(...)`.
- Registers Orchestrator session in `SteeringHub` under `"orchestrator"` so plain text sent mid-turn steers the Orchestrator live!
- On completion of an answer when artifacts exist, validates grounding via `validate_response` (logging `response/validation`).
- Keeps `replay_run()`, `fork_from()`, `steer()`, `abort()`, `list_snapshots()`, `diff_snapshot()`, `rollback()`, `get_artifacts()`, `list_workdir_files()`, `get_metrics()`, `get_tracebacks()`, `get_tasks()`, `get_threads()`, `get_board()`.

### 9. `src/harness/tui/app.py` & `src/harness/cli.py`
Minimal zero-mode CLI:
- `python main.py` defaults to `tui` (so `python main.py` launches interactive Orchestrator immediately!).
- In `tui`:
  - Plain text ALWAYS goes to `orch.send(text)` when idle, or `orch.steer("orchestrator", text)` when mid-turn!
  - Only **5** slash commands:
    - `/steer <expert> <msg>` — explicitly steer a specific expert thread
    - `/threads` — display live threads (`running | waiting | done | failed | killed`) + Task Tracker table
    - `/board [stage|file]` — display shared board, artifacts, or workdir files
    - `/abort` — abort active work
    - `/quit` — exit cleanly

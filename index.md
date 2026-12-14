# Repository Traversal Map

Minimal, event-sourced multi-agent research and software engineering harness. One persistent zero-mode Streaming Orchestrator coordinates specialist expert threads, shared tasks, board notes, per-stage audits, artifacts, and errors; `events.jsonl` is the ledger of record.

## Layout

```text
.
├── main.py                      # Root launcher (defaults to tui): tui | run | serve | trace | replay | fork
├── pyproject.toml               # Package metadata, dependencies, pytest config (src layout)
├── README.md                    # Setup, quickstart, CLI, WebUI, configuration, and tests
├── BACKLOG.md                   # Completed architecture milestones and future roadmap
├── docs/
│   └── ARCHITECTURE.md          # Detailed runtime, tool surface, audit, and observability spec
├── src/harness/
│   ├── cli.py                   # Argparse CLI (defaults to tui), provider/model/tier/rerun flags, serve/trace/replay/fork
│   ├── config.py                # Frozen Settings, intelligence tiers (fast|balanced|deep), cross-platform Pi discovery
│   ├── runtime/protocol.py      # Delta, Reply, ToolCall, ToolSpec, ToolHandler, AgentSession protocol
│   ├── runtime/pi_rpc.py        # Unified Pi RPC runtime (--no-mcp) + Bearer-authenticated localhost tool bridge
│   ├── runtime/pi_bridge.ts     # Pi extension: native JSON-Schema tools, custom providers, read/write/owned_files/budget guards
│   ├── runtime/factory.py       # make_session (PiRPCSession for all live providers), FakeSession, ReplaySession
│   ├── orchestrator/engine.py   # StreamingOrchestrator (zero modes, 7 native tools, rerun caps/events, replay, fork)
│   ├── orchestrator/team.py     # ExpertThread + TeamManager (scoped Pi built-ins + custom tools, message, kill, disjoint files)
│   ├── orchestrator/tools.py    # Compact native JSON-Schema tool builder + per-role Pi built-in scoping
│   ├── orchestrator/board.py    # SharedBoard: sectioned runs/<id>/board/<stage>/<section>.md + board/write events
│   ├── orchestrator/tasks.py    # Event-backed TaskTracker shared across Orchestrator and all experts
│   ├── orchestrator/snapshots.py # Versioned v1/v2 snapshots, unified diffs, auto-snapshot rollback
│   ├── orchestrator/steer.py    # SteeringHub: live mid-flight delivery or safe-boundary queue
│   ├── phases/base.py           # RunEnvelope, ExpertSpec, ROSTER, verbatim_block, save_artifact
│   ├── audit/rules.py           # Per-stage deterministic checks (5 stages), verbatim fidelity, PIVOTAL attribution, MVP smoke check, response validation
│   ├── audit/auditor.py         # audit_stage (0-LLM deterministic first, then fresh deep-tier read-only LLM Auditor -> PASS|WARN|BLOCK+fix_prompt)
│   ├── audit/friction.py        # End-of-run friction/what-worked audit condensed into SQLite memory
│   ├── experiments/hashing.py   # Sole hashing site: repro_key(inputs, config) for multi-config spikes
│   ├── experiments/runner.py    # Subprocess spike runner, cached by repro_key
│   ├── memory/store.py          # SQLite FTS5 auto-memory (facts, experiments, friction, conclusions)
│   ├── research_tools/web.py    # Web search (Firecrawl/Tavily keyed; keyless Exa MCP + arXiv default) + 75/25 head/tail fetch
│   ├── observability/events.py  # Append-only EventLog + derive_state/messages/metrics/tasks/threads
│   ├── observability/inspector.py # Read-only timeline, causal_chain(parent_id), tasks, threads, tracebacks, replay, summary
│   ├── observability/wire.py    # Verbatim request/response JSON dumps + index.jsonl
│   ├── observability/errors.py  # HarnessError hierarchy + structured traceback capture
│   ├── hooks/registry.py        # Fault-isolated priority-ordered execution hooks (6 lifecycle points)
│   ├── tui/app.py               # Zero-mode Rich streaming CLI (plain text -> Orchestrator; /steer, /threads, /board, /abort, /quit)
│   ├── ui/dist/                 # Built extended llama.cpp WebUI bundle served by the Gateway
│   └── gateway/app.py           # FastAPI Gateway: OpenAI-compatible SSE + Swarm API (/props, /api/config, /runs/{id}/*)
├── webui/                       # Vendored MIT llama.cpp WebUI (SvelteKit) + Swarm UI extension slice (see webui/UPSTREAM.md)
├── openwebui/harness_pipe.py     # Drop-in Open WebUI Pipe emitting live phase/expert status + Panel link
├── tests/core/                  # Core unit tests (orchestration loop, team guards, auditing, observability)
└── tests/interactions/          # User-interaction E2E tests (CLI/steering, gateway/WebUI, reference tasks, opt-in live E2E)
```

## Execution Flow

```text
main.py  (defaults to tui)
  → cli.py (Settings, provider/model/tiers/budgets)
  → tui/app.py or gateway/app.py (zero-mode streaming entry)
  → StreamingOrchestrator.send()
    ├── TeamManager (parallel scouts, single-agent prd_spec, disjoint-file impl, message, kill)
    ├── TaskTracker (event-backed tasks shared with every expert)
    ├── SharedBoard (runs/<id>/board/<stage>/<section>.md)
    ├── Auditor.audit_stage()  (deterministic 0-LLM rules → deep-tier read-only LLM + fix_prompt)
    ├── ExperimentRunner (run_spike, repro_key caching) + research_tools (scoped Pi fs tools + web)
    ├── MemoryStore (SQLite FTS5 task recall + recent workflow conclusions)
    └── Observability (events.jsonl, wire/, tracebacks, snapshots/diff/rollback, replay, fork)
```

## Core Invariants

- **Zero modes, streaming only.** `send()` is the sole user-facing entry point. Plain text always goes to the Orchestrator (or steers it mid-turn); the CLI exposes only 5 explicit `/` commands (`/steer`, `/threads`, `/board`, `/abort`, `/quit`).
- **Fresh clean contexts + swarm thread lifecycle.** Every `spawn_expert` opens a clean context window; completed workers stay `waiting` (zero token cost, resumable via `expert(action="message")`); `expert(action="kill")` closes a stuck thread for clean respawn.
- **Safe parallelism.** Research scouts and disjoint-`owned_files` implementation workers execute concurrently; overlapping `owned_files` are rejected up front. `prd_spec` is strictly single-agent (`parallel_allowed=False` + `asyncio.Lock`) across `prd` → spikes → `spec`.
- **Per-stage audit gate (deterministic first).** `audit_stage` runs at the end of every stage (`planning` → `prd` → `spec` → `implementation` → `qa`). Deterministic rules run first at 0 LLM tokens; only when they pass does the independent read-only `deep`-tier Auditor run and emit `PASS | WARN | BLOCK | FIX: ...`.
- **Verbatim request propagation.** `RunEnvelope.user_prompt` is never rewritten; `save_artifact` and `spawn_expert` carry the exact user request into every stage.
- **Single hashing site.** Only `experiments/hashing.py` derives `repro_key`, returning `None` unless inputs are explicit and multiple configurations vary.
- **Append-only ledger.** `<run>/events.jsonl` is the single source of truth; state, tasks, threads, messages, metrics, and `RunInspector` are pure projections.

## Common Commands

```bash
uv sync --extra dev

# Interactive streaming CLI
uv run python main.py

# Single task, then inspect, replay, or fork
uv run python main.py run "Build a CLI that ..."
uv run python main.py trace runs/<run_id>
uv run python main.py replay runs/<run_id>
uv run python main.py fork runs/<run_id> --from implementation --provider local

# Start Gateway + Swarm WebUI (and optional frontend rebuild)
cd webui && npm ci && npm run build && cd ..
uv run python main.py serve --port 8090

# Run offline tests
uv run pytest tests/core -q
uv run pytest tests/interactions -q
```

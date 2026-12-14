# Roadmap & Backlog

Completed architectural milestones and planned future improvements.

## Completed

- [x] **Zero-Mode Streaming Orchestrator (`orchestrator/engine.py`):** Persistent streaming Orchestrator agent owning 7 consolidated native JSON-Schema tools (`spawn_expert`, `expert`, `tasks`, `read`, `write`, `audit_stage`, `run`) with mid-flight steering and grounded response validation.
- [x] **Unified Pi RPC Runtime & Role-Scoped Built-Ins (`runtime/pi_rpc.py`, `runtime/pi_bridge.ts`, `orchestrator/tools.py`):** Every live provider (OpenAI, Anthropic, OpenRouter, DeepSeek, Command Code, local `llama-server`, Ollama, or any custom OpenAI-compatible `--base-url`) runs through `PiRPCSession` (`--no-mcp -e pi_bridge.ts`) with native tool calling, cross-platform Pi discovery, role-scoped Pi built-ins (`read`/`ls`/`find`/`grep` for research, `read`/`edit`/`write` for implementation, `read`/`bash` for QA), and `pi.on("tool_call")` path/`owned_files`/budget guards.
- [x] **Team Lifecycle (`orchestrator/team.py`):** Fresh context window on `spawn_expert`; completed experts stay `waiting` (idle, resumable via `expert(action="message")`); explicit `expert(action="kill")` + fresh respawn. Parallel `research` scouts and disjoint-`owned_files` implementation workers; strictly single-agent `prd_spec` (`parallel_allowed=False` + `asyncio.Lock`).
- [x] **Shared Task Tracker & Sectioned Board (`orchestrator/tasks.py`, `orchestrator/board.py`):** Event-backed `tasks` shared across the Orchestrator and all experts (`derive_tasks()` pure projection over `events.jsonl`) plus sectioned `runs/<id>/board/<stage>/<section>.md`.
- [x] **Per-Stage Audit Gate & Rerun Controls (`audit/rules.py`, `audit/auditor.py`, `orchestrator/engine.py`):** Deterministic rules run first (0 LLM tokens) at every stage (`planning` → `prd` → `spec` → `implementation` → `qa`) before invoking the fresh read-only deep-tier Auditor (`PASS | WARN | BLOCK | FIX: ...`). Tracks `rerun` events, stuck-signature detection, configurable `max_reruns`, and tier escalation.
- [x] **Configurable Intelligence Tiers & Runtime Limits (`config.py`, `gateway/app.py`):** Role→tier (`deep`: `orchestrator`/`auditor`/`prd_spec`; `balanced`: `implementation`/`qa`/`experiment`; `fast`: `research`/`friction`), tier→model (including mixed-provider `provider::model@effort`), thinking effort, rerun caps, QA↔implementation cycle limit (`max_qa_impl_cycles`), per-role tool-call budgets (`role_tool_budgets`), timeouts, and context limits configurable via CLI, `HARNESS_*` env vars, or `/api/config`.
- [x] **Auto-Memory & Friction Self-Improvement (`memory/store.py`, `audit/friction.py`):** SQLite FTS5 store caching verified multi-config experiment spikes (`repro_key`) and recalling relevant findings and recent workflow friction conclusions on Turn 1.
- [x] **Extended Swarm WebUI & Gateway (`gateway/app.py`, `webui/`, `openwebui/harness_pipe.py`):** MIT-licensed `llama.cpp` SvelteKit WebUI extended with a 4-tab Swarm dock (`Overview`, `Board`, `Members`, `Graph + Timeline Scrubber`), OpenAI-compatible `/v1/chat/completions`, redacted `/api/config`, and archived-run read parity.

## Planned / Future Improvements

- [ ] **Multi-Model Fork Benchmarks:** Compare local open-source MoE models and hosted frontier models from identical `plan.md` / `spec.md` forks via `main.py fork`.
- [ ] **Isolated Execution Sandbox:** Optional rootless container execution (Podman/Docker) for untrusted generated MVPs and experiment spikes.
- [ ] **Authenticated Remote Gateway:** Optional Bearer-token authentication and reverse-proxy hardening for exposing the Gateway beyond `127.0.0.1`.
- [ ] **Cross-Run Analytics & Replay Diffs:** Compare token spend, latency, rerun rates, and audit outcomes across archived `runs/<id>/events.jsonl` trajectories.

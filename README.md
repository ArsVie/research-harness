# Research Harness

A minimal, event-sourced multi-agent research and software engineering harness. One persistent, zero-mode **Streaming Orchestrator** coordinates specialist agents across research, specification, experimentation, implementation, and QA—enforcing deterministic validation rules before spending tokens on an independent read-only LLM Auditor.

## Purpose & Architectural Direction

Most agent frameworks either hide orchestration behind heavy abstractions or hardcode rigid turn-by-turn pipelines. Research Harness takes the opposite approach:

- **Minimal Python orchestration, native runtime transport.** All delegation, parallelism guards, task tracking, auditing, rerun control, steering, snapshots, memory, and observability live in a small vertical-slice Python codebase (`src/harness/`). LLM servicing, streaming, native JSON-Schema function calling, and low-level file/shell primitives are delegated to a single live subprocess runtime: [Pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent) over RPC (`pi --mode rpc --no-mcp -e pi_bridge.ts`).
- **Zero-mode conversational control.** `StreamingOrchestrator.send()` is the sole user-facing entry point. Users never toggle between "plan", "ask", or "edit" modes—plain text always talks to the Orchestrator (or steers it live mid-turn), whether starting a full build, asking grounded questions about generated code, or requesting targeted changes.
- **Role-scoped capabilities, enforced in code.** Rather than relying on prompt prohibitions, `pi_bridge.ts` scopes Pi's built-in tools per role and intercepts `tool_call` events to enforce workspace boundaries, allowed read roots, disjoint file ownership for parallel implementers, and tool-call budgets.
- **Evidence-grounded stages & deterministic-first auditing.** The verbatim user prompt propagates into every stage artifact. Pivotal research and spec claims must carry verifiable `-> <source>` attributions (URLs, local file paths, memory entries, or reproducible Python experiment spikes). At the end of every stage (`planning → prd → spec → implementation → qa`), deterministic checks run first at zero LLM cost; only when they pass does a fresh, read-only Auditor evaluate semantic fidelity.
- **Append-only observability & replay.** Every run writes an append-only `events.jsonl` ledger with `parent_id` causal chains, verbatim `wire/` dumps, and full tracebacks. UI state, metrics, task lists, thread states, `trace`, `replay`, and `fork` are pure projections over that ledger.

See [index.md](index.md) for the repository traversal map and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the detailed runtime specification.

## Prerequisites

- **Python 3.12+** and [uv](https://docs.astral.sh/uv/)
- **Node.js 20+** and the **Pi Coding Agent CLI** (required for live model execution across all providers):

```bash
npm install -g @earendil-works/pi-coding-agent
```

Pi is auto-discovered from `pi` on `PATH` (or a bundled `%LOCALAPPDATA%/pi-node/current` install on Windows). To point at a custom installation, set `PI_NODE_EXE` and `PI_CLI_JS`.

- **Model credentials or a local server:** any OpenAI-compatible API key (OpenAI, OpenRouter, DeepSeek, etc.), a provider configured in Pi (Anthropic, Command Code, etc.), or a local `llama-server` / Ollama instance.

## Quickstart

```bash
git clone https://github.com/ArsVie/research-harness.git
cd research-harness
uv sync --extra dev
```

### Run with any OpenAI-compatible provider

```bash
export OPENAI_API_KEY="sk-..."
uv run python main.py --provider openai --model gpt-4.1
```

Or OpenRouter / DeepSeek / custom endpoints:

```bash
export OPENROUTER_API_KEY="sk-or-..."
uv run python main.py \
  --provider openrouter \
  --base-url https://openrouter.ai/api/v1 \
  --api-key-env OPENROUTER_API_KEY \
  --model anthropic/claude-sonnet-4 \
  --effort high
```

### Run locally with `llama-server` or Ollama

```bash
# Local llama.cpp server (default http://127.0.0.1:8080/v1)
uv run python main.py --provider local --base-url http://127.0.0.1:8080/v1 --model Qwen3.6-35B-A3B

# Local Ollama (default http://127.0.0.1:11434)
uv run python main.py --provider ollama --model qwen3:8b
```

### Run with any Pi-configured provider (Anthropic, Command Code, etc.)

```bash
uv run python main.py --provider anthropic --model claude-sonnet-4 --effort medium
```

## CLI Usage

Running `uv run python main.py` launches the interactive zero-mode streaming CLI by default:

```bash
# Interactive streaming session (optionally mount local directories for file research)
uv run python main.py --root ./my-project

# Run a single non-interactive task end to end
uv run python main.py run "Build a minimal CLI that converts CSV to JSON with unit tests"

# Inspect, deterministically replay, or fork an archived run from a stage
uv run python main.py trace runs/<run_id>
uv run python main.py replay runs/<run_id>
uv run python main.py fork runs/<run_id> --from implementation --provider local
```

Inside the interactive CLI:
- **Plain text** talks to the Orchestrator when idle, or steers it live mid-turn when busy.
- **Five explicit commands:** `/steer <expert> <msg>` (steer or resume a specific expert thread), `/threads` (live threads + task table), `/board [stage|file]` (inspect board notes, stage artifacts, or generated workdir files), `/abort`, and `/quit`.

Each run writes a self-contained directory at `runs/<run_id>/` containing `events.jsonl`, `artifacts/`, `board/`, `workdir/`, `spikes/`, `snapshots/`, and `wire/`.

## WebUI & OpenAI-Compatible Gateway

Start the FastAPI Gateway and built-in Team WebUI (extended from `llama.cpp`'s MIT-licensed SvelteKit WebUI):

```bash
uv run python main.py serve --port 8090
```

Open `http://127.0.0.1:8090/` for the zero-mode Orchestrator chat (with collapsible live **Thinking**, step-by-step **Activity**, and prompt-titled run sidebar) alongside the 4-tab Team dock:
- **Overview:** verbatim goal, 5-stage audit stepper (`det` vs `llm` verdicts + `fix_prompt`), grouped Task Tracker, Snapshots/Diff/Rollback, and on-demand Friction Audit card (works on archived runs too).
- **Board:** live team feed plus a file browser for shared board notes, stage artifacts, and generated workdir files (with **Open** in browser tab and **Explorer** reveal).
- **Members:** live expert roster (`running`, `idle`, `done`, `failed`, `killed`) with per-member token counts, isolated per-thread transcripts, tool calls, inline Steer/Resume, and Kill.
- **Graph:** live delegation topology and an `events.jsonl` Timeline Scrubber (`seq 1..N`).

The Gateway also exposes OpenAI-compatible `/v1/chat/completions` & `/v1/models` endpoints (for connecting Open WebUI or other OpenAI clients; see [openwebui/harness_pipe.py](openwebui/harness_pipe.py)) and a redacted runtime configuration API at `/api/config`.

To rebuild the frontend bundle after editing `webui/` (requires Node.js 20+):

```bash
cd webui
npm ci
npm run build
```

## Configuration & Intelligence Tiers

Roles map to three configurable intelligence tiers (`fast`, `balanced`, `deep`):
- **`deep`:** `orchestrator`, `auditor`, `prd_spec`
- **`balanced`:** `implementation`, `qa`, `experiment`
- **`fast`:** `research`, `friction`

Mix providers or override tiers per role via CLI flags, environment variables, or `/api/config`:

```bash
# Override role tiers and mix local + remote models across tiers
uv run python main.py \
  --provider openai \
  --model gpt-4.1 \
  --role-tier qa=deep \
  --tier-model fast=local::Qwen3.6-35B-A3B
```

Key environment variables (all optional, with defaults in [src/harness/config.py](src/harness/config.py)):

| Variable | Default | Purpose |
|---|---|---|
| `HARNESS_PROVIDER` | `command-code` | Active provider (`command-code`, `openai`, `anthropic`, `openrouter`, `deepseek`, `google`, `local`, `ollama`, or any OpenAI-compatible name) |
| `HARNESS_OPENAI_BASE_URL` / `OPENAI_BASE_URL` | — | Custom OpenAI-compatible endpoint URL |
| `HARNESS_OPENAI_API_KEY` / `OPENAI_API_KEY` | — | API key for OpenAI-compatible endpoints |
| `HARNESS_MODEL` / `HARNESS_OPENAI_MODEL` | — | Default model ID (`[provider::]model[@effort]`) |
| `HARNESS_THINKING_EFFORT` | — | Reasoning effort (`none`, `minimal`, `low`, `medium`, `high`, `xhigh`) |
| `HARNESS_ROLE_TIERS` / `HARNESS_TIER_MODELS` / `HARNESS_TIER_EFFORTS` | — | Comma-separated `k=v` or JSON overrides |
| `HARNESS_AUTO_RERUN` | `false` | Auto-retry semantic audit failures without pausing (`true` by default in `run`) |
| `HARNESS_MAX_RERUNS` | `2` | Maximum automatic stage retries before requiring user approval |
| `HARNESS_MAX_QA_IMPL_CYCLES` | `3` | Maximum QA ↔ implementation fix rounds (`0` = unlimited) before pausing for approval |
| `HARNESS_MAX_STEPS` | `80` | Orchestrator tool-call step budget per turn |
| `HARNESS_ROLE_TOOL_BUDGETS` | per-role | Per-role max tool calls (`research=25`, `prd_spec=35`, `experiment=45`, `qa=50`, `implementation=60`, `orchestrator=80`) |
| `HARNESS_SMOKE_TIMEOUT_S` / `HARNESS_SPIKE_TIMEOUT_S` / `HARNESS_WEB_TIMEOUT_S` | `60` / `20` / `15` | Subprocess & web request timeouts (seconds) |
| `HARNESS_CONTEXT_WINDOW` / `HARNESS_MAX_TOKENS` | `128000` / `16384` | Context and output token limits for custom/local endpoints |
| `HARNESS_ENABLE_FRICTION_AUDIT` | `false` | Automatically condense run friction & lessons into SQLite memory |
| `FIRECRAWL_API_KEY` / `TAVILY_API_KEY` | — | Optional web-search backends (defaults to keyless Exa MCP + arXiv) |

## Memory, Hooks & Self-Improvement

- **Auto-memory (`src/harness/memory/store.py`):** SQLite FTS5 store (`data/memory.db`) that caches verified multi-config experiment outcomes and recalls relevant prior findings and recent workflow lessons on Turn 1.
- **Friction audit (`src/harness/audit/friction.py`):** Enable with `--friction`, `HARNESS_ENABLE_FRICTION_AUDIT=1`, or by asking the Orchestrator; condenses run friction points and what worked into memory for subsequent runs.
- **Execution hooks (`src/harness/hooks/registry.py`):** Priority-ordered, fault-isolated hooks on `before_agent`, `after_agent`, `before_tool`, `after_tool`, `on_audit`, and `on_error`.

## Tests

The offline test suite runs without network calls or API keys:

```bash
uv run pytest tests/core -q          # orchestration loop, team guards, auditing, observability
uv run pytest tests/interactions -q  # CLI/steering, gateway & Swarm WebUI, end-to-end reference tasks
```

Opt-in live integration tests:

```bash
# Live Pi RPC test (requires configured Pi provider credentials)
HARNESS_LIVE_E2E=1 uv run pytest tests/interactions/test_live_pi_e2e.py -v -s

# Live local llama-server test (default http://127.0.0.1:8080/v1)
HARNESS_LIVE_LOCAL_E2E=1 uv run pytest tests/interactions/test_live_local_moe_e2e.py -v -s
```

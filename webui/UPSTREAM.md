# UPSTREAM — Vendored llama.cpp WebUI

This directory contains the stock `llama.cpp` WebUI, vendored and adapted so it builds into
`src/harness/ui/dist/` and is served directly by the Gateway.

## Source

- **Upstream repo:** `https://github.com/ggml-org/llama.cpp`
- **Pinned commit:** `cc08aba60c975b2031df3118d4cc5ecc68ab4833`
- **License:** MIT (see `LICENSE`)

## Upstream → local layout

| Upstream path | Local path |
|---|---|
| `ui/apps/chat/` | `webui/` |
| `ui/lib/ui/` | `webui/lib/ui/` |
| `ui/lib/voice/` | `webui/lib/voice/` |
| `ui/lib/harness/` | `webui/lib/harness/` |
| `ui/lib/huggingface/` | `webui/lib/huggingface/` |
| `ui/lib/mcp/` | `webui/lib/mcp/` |
| `ui/lib/demo/` | `webui/lib/demo/` |
| `LICENSE` | `webui/LICENSE` |

Upstream `.git`, `node_modules/`, `dist/`, and `.svelte-kit/` were excluded when copying.

## Build & Path Adaptations

Minimal structural adaptations keep the vendored upstream easy to update while mounting the
Swarm UI slice in separate files:

- **`package.json`**
  - `@ggml-org/llama-demo` dependency: `file:../../lib/demo` → `file:./lib/demo`.
  - `dev` script: `bash scripts/dev.sh` → `vite dev --host 127.0.0.1 --port 5173`.
  - `dev:chat-only` script: `VITE_PUBLIC_AGENTIC=false bash scripts/dev.sh` → `vite dev --host 127.0.0.1 --port 5173`
    (no `bash` dependency on Windows).
- **`vite.config.ts`**
  - All `../../lib/` source paths → `./lib/` (`LLAMA_VOICE_SOURCE`, `LLAMA_HUGGINGFACE_ROOT`,
    `LLAMA_MCP_ROOT`, `LLAMA_HARNESS_ENTRY`, `LLAMA_HARNESS_TRACE_ENTRY`, `server.fs.allow`).
  - Default build output `outDir`: `./dist` → `../src/harness/ui/dist` (still overridable via
    `LLAMA_UI_OUT_DIR`).
  - Default dev proxy target `SERVER_ORIGIN`: `http://localhost:9931` → `http://127.0.0.1:8090`
    (still overridable via `VITE_PUBLIC_SERVER_ORIGIN`).
  - `server.proxy` now also proxies the Gateway routes `/api` and `/runs` alongside the existing
    `/cors-proxy`, `/models`, `/props`, `/slots`, `/tokenize`, `/tools`, `/v1`.
  - UI test project exclude: `../../lib/ui/tests/**` → `lib/ui/tests/**`.
- **`scripts/llama-ui.js`**
  - `new URL('../../../lib/ui/', import.meta.url)` → `new URL('../lib/ui/', import.meta.url)`.
- **`tsconfig.json`**
  - All `../../lib/` path mappings and includes → `./lib/`.
- **`src/lib/constants/pwa.constants.ts`**
  - `BUILD_CONFIG.OUTPUT_DIR`: `./dist` → `../src/harness/ui/dist`.
- **Relative `lib/` paths (post-copy cleanup)**
  - `src/app.css`: `../../../lib/` → `../lib/` (3 `@source`/`@import` lines).
  - `src/lib/stores/agentic/harness-chat-only.ts`: `../../../../../../lib/harness/src/` →
    `../../../../lib/harness/src/` (2 re-export lines).
  - `tests/stories/voice/fixtures.ts`: `../../../../../lib/ui/tests/stories/voice/fixtures` →
    `../../../lib/ui/tests/stories/voice/fixtures`.
- **Repo `.gitignore`**
  - Added `webui/node_modules/`, `webui/.svelte-kit/`, `webui/test-results/`, `webui/dev-dist/`.

## Building

```bash
cd webui
npm ci
npm run check
npm run build
```

Build output lands in `src/harness/ui/dist/` and is served by the Gateway
(`uv run python main.py serve --port 8090`).

## Local Swarm UI Extension Slice

Additive only: the Research Harness slice lives in its own files and the upstream components gain at most a
minimal mount hook, so re-vendoring a newer upstream stays a mechanical diff.

- **Store** — `src/lib/stores/swarm.svelte.ts` (reactive `swarmStore`: runs, active run, projection
  chat/threads/tasks/board, busy state, `connect()`/`disconnect()`, `selectRun`, `sendTurn`,
  `steerThread`, `startNewRun`, `togglePane`) with all wire shapes in
  `src/lib/stores/swarm-types.ts`.
- **Components** — `src/lib/components/app/swarm/` (7): `SwarmPane.svelte`, `OverviewTab.svelte`,
  `BoardTab.svelte`, `MembersTab.svelte`, `GraphTab.svelte`, `PendingApprovalCard.svelte`,
  `SwarmSettingsModal.svelte`.
- **Minimal mount hooks** (4), each a few lines around the existing markup:
  - `src/routes/+layout.svelte` — `swarmStore.connect()`/`disconnect()`, the pane toggle keybinding,
    `<SwarmPane />` and `<SwarmSettingsModal />`.
  - `src/lib/components/app/navigation/SidebarNavigation/SidebarNavigation.svelte` — runs list, active
    / archived badge, `+ New Run`.
  - `src/lib/components/app/chat/ChatScreen/ChatScreen.svelte` — `swarmMode`: route the composer to
    the Orchestrator (`sendTurn`, or `steerThread('orchestrator', ...)` while busy).
  - `src/lib/components/app/chat/ChatScreen/ChatScreenForm.svelte` — `swarmMode` skips the upstream
    model-selection gate (the Gateway owns the model).

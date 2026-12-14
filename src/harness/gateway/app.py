"""Thin OpenAI-compatible FastAPI control plane and live run-control gateway."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    PlainTextResponse,
    StreamingResponse,
)

from ..config import (
    DEFAULT_ROLE_TIERS,
    Settings,
    THINKING_EFFORTS,
    TIERS,
    resolve_model,
    resolve_model_spec,
    resolve_role_tier,
    resolve_role_tool_budget,
    split_model_spec,
)
from ..memory.store import MemoryStore
from ..observability.events import derive_state, derive_tasks, derive_threads
from ..observability.inspector import RunInspector
from ..orchestrator.engine import StreamingOrchestrator
from ..orchestrator.snapshots import diff_snapshot, list_snapshots
from ..phases.base import ROSTER
from ..runtime.factory import SessionFactory

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
MODELS = ("harness-orchestrator", "harness-orchestrator-local", "harness-orchestrator-ollama")
UI_DIR = Path(__file__).resolve().parent.parent / "ui"
DIST_DIR = UI_DIR / "dist"

_ROLE_KEYS = tuple(DEFAULT_ROLE_TIERS)
_INT_CONFIG = (
    "max_reruns",
    "max_qa_impl_cycles",
    "max_steps",
    "max_expert_tool_calls",
    "context_window",
    "max_tokens",
)
_FLOAT_CONFIG = ("smoke_timeout_s", "spike_timeout_s", "web_timeout_s")
_ARTIFACT_FILES = {
    "planning": "plan.md",
    "prd": "prd.md",
    "spec": "spec.md",
    "prd_spec": "prd_spec.md",
    "implementation": "implementation.md",
    "qa": "qa.md",
}
_MAX_TEXT = 262144
_RESERVED_SLOTS = {"default", "local", "ollama"}
_SETUP_HTML = (
    "<!doctype html><html><head><meta charset='utf-8'><title>Research Harness UI</title></head>"
    "<body><h1>Research Harness UI is not built</h1>"
    "<p>Build the SvelteKit bundle in <code>webui/</code> to use the web interface.</p>"
    "</body></html>"
)


def _frame(ev: dict[str, Any]) -> str:
    kind, agent, data = ev.get("kind", ""), ev.get("agent", ""), ev.get("data") or {}
    if kind == "chunk":
        return str(data.get("text") or "")
    if kind == "phase/start":
        return f"\n\n## {ev.get('phase') or agent}\n\n"
    if kind == "phase/end":
        return "" if data.get("ok", True) else "\n\n_(failed)_\n\n"
    if kind == "agent/start":
        return f"\n\n**{agent or 'agent'}**\n\n"
    if kind == "tool/call":
        return f"\n\n> `{data.get('name', 'tool')}`\n\n"
    if kind == "artifact":
        return f"\n\n_artifact:_ `{data.get('name') or data.get('path')}`\n\n"
    if kind == "audit/verdict":
        warnings = data.get("warnings") or []
        suffix = f" — {', '.join(str(w) for w in warnings)}" if warnings else ""
        return f"\n\n**audit:** {'ok' if data.get('ok') else 'rerun'}{suffix}\n\n"
    if kind == "rerun/pending":
        return f"\n\n**pending rerun from** `{data.get('from') or ev.get('phase', '')}` (approve to continue)\n\n"
    if kind == "snapshot":
        return f"\n\n_snapshot:_ `{data.get('version', '')}`\n\n"
    if kind == "rerun":
        return f"\n\n**rerun from** `{data.get('from') or ev.get('phase', '')}`\n\n"
    if kind == "rerun/declined":
        return f"\n\n**rerun declined from** `{data.get('from') or ev.get('phase', '')}`\n\n"
    if kind == "exception":
        return f"\n\n**error ({agent or ev.get('phase')}):** {data.get('message', '')}\n\n"
    if kind == "thread/state":
        return (
            f"\n\n_thread:_ `{data.get('name') or agent}` "
            f"({data.get('role', '')}, {data.get('tier', '')}) → **{data.get('state', '')}**\n\n"
        )
    if kind == "task/create":
        return (
            f"\n\n_task:_ `{data.get('id', '')}` "
            f"[{data.get('stage', '')}] {data.get('title', '')}\n\n"
        )
    if kind == "task/update":
        status = data.get("status") or ""
        notes = data.get("notes") or ""
        suffix = f" ({notes})" if notes else ""
        return f"\n\n_task:_ `{data.get('id', '')}` → **{status}**{suffix}\n\n"
    if kind == "board/write":
        return (
            f"\n\n_board:_ `{data.get('stage', '')}/{data.get('section', '')}` "
            f"({data.get('chars', 0)} chars)\n\n"
        )
    if kind == "stage/audit":
        return (
            f"\n\n_stage audit:_ `{data.get('stage') or ev.get('phase', '')}` "
            f"**{'PASS' if data.get('ok') else 'BLOCK'}** "
            f"(det={'ok' if data.get('deterministic_ok', True) else 'fail'})\n\n"
        )
    return ""


def _sse(payload: dict[str, Any]) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False, default=str) + "\n\n"


def _model_of(settings: Settings) -> str:
    return resolve_model_spec(settings, role="orchestrator").model


def _derive_stage_audits(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    audits: dict[str, dict[str, Any]] = {}
    for ev in events:
        kind = ev.get("kind", "")
        if kind not in {"stage/audit", "audit/verdict"}:
            continue
        data = ev.get("data") or {}
        stage = str(data.get("stage") or ev.get("phase") or "")
        if not stage:
            continue
        audits[stage] = {
            "stage": stage,
            "ok": bool(data.get("ok")),
            "deterministic_ok": bool(
                data.get("deterministic_ok", True) if kind == "audit/verdict" else data.get("deterministic_ok")
            ),
            "violations": list(data.get("violations") or []),
            "warnings": list(data.get("warnings") or []),
            "fix_prompt": data.get("fix_prompt", ""),
            "llm_notes": data.get("llm_notes", ""),
            "seq": ev.get("seq"),
            "ts": ev.get("ts"),
        }
    return audits


def _derive_spikes(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    spikes: list[dict[str, Any]] = []
    for ev in events:
        if ev.get("kind") != "spike":
            continue
        data = ev.get("data") or {}
        spikes.append(
            {
                "seq": ev.get("seq"),
                "ts": ev.get("ts"),
                "spike_id": data.get("spike_id", ""),
                "hypothesis": data.get("hypothesis", ""),
                "summary": data.get("summary", ""),
                "outcomes": list(data.get("outcomes") or []),
            }
        )
    return spikes


def _list_board_sections(run_dir: Path | None) -> list[dict[str, Any]]:
    if run_dir is None:
        return []
    board = run_dir / "board"
    if not board.is_dir():
        return []
    return [
        {"stage": p.parent.name, "section": p.stem, "chars": p.stat().st_size}
        for p in sorted(board.glob("*/*.md"))
    ]


def _merge_threads(
    events: list[dict[str, Any]], orch: StreamingOrchestrator | None
) -> dict[str, dict[str, Any]]:
    threads = derive_threads(events)
    if orch is None or orch.team is None:
        return threads
    for name, th in orch.team.threads.items():
        entry = threads.setdefault(
            name,
            {
                "name": name,
                "role": "",
                "state": "waiting",
                "owned_files": [],
                "task_id": "",
                "tier": "",
                "turns": 0,
                "errors": 0,
            },
        )
        entry.update(
            {
                "role": getattr(th, "role", entry.get("role", "")),
                "state": getattr(th, "state", entry.get("state", "")),
                "owned_files": list(getattr(th, "owned_files", ()) or ()),
                "task_id": getattr(th, "task_id", entry.get("task_id", "")),
                "tier": getattr(th, "tier", entry.get("tier", "")),
                "turns": getattr(th, "turns", entry.get("turns", 0)),
                "errors": len(getattr(th, "errors", ()) or ()),
            }
        )
    return threads


def _thread_messages(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    buf = ""

    def flush() -> None:
        nonlocal buf
        if buf:
            out.append({"role": "assistant", "kind": "chunk", "text": buf})
            buf = ""

    for ev in events:
        kind = ev.get("kind", "")
        data = ev.get("data") or {}
        if kind == "chunk":
            buf += str(data.get("text") or "")
            continue
        flush()
        if kind in {"prompt", "turn/start", "message"}:
            text = data.get("text") or data.get("message") or data.get("prompt") or ""
            out.append({"role": "user", "kind": kind, "text": str(text)})
        elif kind == "tool/call":
            out.append(
                {
                    "role": "tool",
                    "kind": kind,
                    "name": data.get("name", ""),
                    "args": data.get("args") or data.get("arguments") or {},
                }
            )
        elif kind == "tool/result":
            out.append(
                {
                    "role": "tool",
                    "kind": kind,
                    "name": data.get("name", ""),
                    "text": str(data.get("result") or data.get("text") or ""),
                }
            )
        elif kind == "steer":
            out.append(
                {
                    "role": "user",
                    "kind": kind,
                    "target": data.get("target", ""),
                    "text": str(data.get("message") or data.get("text") or ""),
                }
            )
        elif kind == "exception":
            out.append(
                {
                    "role": "system",
                    "kind": kind,
                    "text": str(data.get("message") or data.get("error") or ""),
                }
            )
    flush()
    return out


def _parse_kv(value: Any) -> dict[str, str]:
    """Parse a JSON object or comma-separated ``key=value`` string into a dict."""
    if isinstance(value, dict):
        return {str(k).strip(): str(v).strip() for k, v in value.items() if str(k).strip()}
    text = str(value or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return {str(k).strip(): str(v).strip() for k, v in obj.items() if str(k).strip()}
        except json.JSONDecodeError:
            pass
    out: dict[str, str] = {}
    for item in text.split(","):
        if "=" not in item:
            continue
        key, val = item.split("=", 1)
        if key.strip() and val.strip():
            out[key.strip().lower()] = val.strip()
    return out


def create_app(
    settings: Settings | None = None, *, session_factory: SessionFactory | None = None
) -> FastAPI:
    settings = settings or Settings.from_env()
    memory = MemoryStore(settings.memory_db)
    orchestrators: dict[str, StreamingOrchestrator] = {}
    runs: list[str] = []
    tasks: set[asyncio.Task[None]] = set()
    bus: set[asyncio.Queue[dict[str, Any]]] = set()
    seen_ids: set[str] = set()
    hooked_logs: set[int] = set()
    default_roots: list[str] = []

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            for t in list(tasks):
                t.cancel()
            for orch in {id(o): o for o in orchestrators.values()}.values():
                orch.close()
            memory.close()

    app = FastAPI(title="Research Harness Gateway", lifespan=lifespan)

    def _redacted_config(s: Settings) -> dict[str, Any]:
        return {
            "provider": s.provider,
            "model": s.model,
            "thinking_effort": s.thinking_effort,
            "openai_base_url": s.openai_base_url,
            "openai_model": s.openai_model,
            "local_url": s.local_url,
            "local_model": s.local_model,
            "ollama_url": s.ollama_url,
            "ollama_model": s.ollama_model,
            "has_api_key": bool(s.openai_api_key or s.local_api_key),
            "role_tiers": {role: resolve_role_tier(s, role) for role in _ROLE_KEYS},
            "role_tiers_raw": s.role_tiers,
            "role_tool_budgets": {
                role: resolve_role_tool_budget(s, role)
                for role in ("orchestrator", "research", "prd_spec", "experiment", "implementation", "qa")
            },
            "role_tool_budgets_raw": s.role_tool_budgets,
            "tier_models": {tier: resolve_model(s, tier) for tier in TIERS},
            "tier_fast": s.tier_fast,
            "tier_balanced": s.tier_balanced,
            "tier_deep": s.tier_deep,
            "tier_models_raw": s.tier_models,
            "tier_efforts": {tier: resolve_model_spec(s, tier=tier).effort for tier in TIERS},
            "tier_efforts_raw": s.tier_efforts,
            "auto_rerun": s.auto_rerun,
            "llm_audit": s.llm_audit,
            "enable_web_search": s.enable_web_search,
            "enable_friction_audit": s.enable_friction_audit,
            **{k: getattr(s, k) for k in (*_INT_CONFIG, *_FLOAT_CONFIG)},
            "roots": list(default_roots),
        }

    def spawn(key: str, custom_settings: Settings | None = None) -> StreamingOrchestrator:
        orch = StreamingOrchestrator(
            custom_settings or settings, session_factory=session_factory, memory=memory
        )
        orchestrators[key] = orch
        _maybe_forward(orch)
        return orch

    def on_disk(run_id: str) -> Path | None:
        if not run_id or any(ch in run_id for ch in ("/", "\\", ":")) or ".." in run_id:
            return None
        base = Path(settings.runs_dir).resolve()
        path = (base / run_id).resolve()
        if path == base or not path.is_relative_to(base):
            return None
        return path if (path / "events.jsonl").is_file() else None

    def live_orch_of(run_id: str) -> StreamingOrchestrator | None:
        orch = orchestrators.get(run_id)
        if orch is None:
            return None
        if orch.run_id != run_id:
            if run_id not in _RESERVED_SLOTS:
                orchestrators.pop(run_id, None)
            return None
        return orch

    def run_dir_of(run_id: str) -> Path | None:
        orch = live_orch_of(run_id)
        if orch is not None:
            return orch.ctx.run_dir if orch.ctx else None
        return on_disk(run_id)

    def all_run_ids() -> list[str]:
        ids: list[str] = []
        active = active_ref["id"]
        if active:
            ids.append(active)
        for run_id in reversed(runs):
            if run_id not in ids:
                ids.append(run_id)
        root = Path(settings.runs_dir)
        if root.is_dir():
            dirs = sorted(
                (p for p in root.iterdir() if p.is_dir() and (p / "events.jsonl").is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            ids.extend(p.name for p in dirs if p.name not in ids)
        return ids

    def selected_run_dir() -> Path | None:
        run_id = active_ref["id"]
        orch = live_orch_of(run_id)
        if orch is not None:
            return run_dir_of(run_id)
        return on_disk(run_id)

    def workdir_files(root: Path) -> list[str]:
        if not root.is_dir():
            return []
        return sorted(
            p.relative_to(root).as_posix()
            for p in root.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        )

    def find(run_id: str) -> StreamingOrchestrator:
        orch = live_orch_of(run_id)
        if orch is not None:
            return orch
        if on_disk(run_id) is not None:
            raise HTTPException(409, "run is archived (read-only)")
        raise HTTPException(404, f"unknown run: {run_id}")

    def broadcast(ev: dict[str, Any]) -> None:
        ev_id = ev.get("id")
        if ev_id:
            if ev_id in seen_ids:
                return
            seen_ids.add(ev_id)
        for queue in list(bus):
            try:
                queue.put_nowait(ev)
            except asyncio.QueueFull:
                pass

    def ensure_log_forwarder(orch: StreamingOrchestrator) -> None:
        log = orch.events
        if log is None:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        key = id(log)
        if key in hooked_logs:
            return
        queue = log.subscribe()
        hooked_logs.add(key)

        async def reader() -> None:
            try:
                while True:
                    broadcast(await queue.get())
            except asyncio.CancelledError:
                raise
            finally:
                try:
                    log.unsubscribe(queue)
                except Exception:
                    pass

        task = asyncio.create_task(reader())
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    def _maybe_forward(orch: StreamingOrchestrator) -> None:
        try:
            ensure_log_forwarder(orch)
        except RuntimeError:
            pass

    spawn("default")
    active_ref: dict[str, Any] = {"id": "", "orch": orchestrators["default"]}

    def note(orch: StreamingOrchestrator, ev: dict[str, Any]) -> None:
        _maybe_forward(orch)
        run_id = orch.run_id
        for key, value in list(orchestrators.items()):
            if key not in _RESERVED_SLOTS and value is orch and key != run_id:
                orchestrators.pop(key, None)
        if run_id:
            orchestrators[run_id] = orch
            if run_id not in runs:
                runs.append(run_id)
            if active_ref["id"] != run_id:
                active_ref.update(id=run_id, orch=orch)
                broadcast({"kind": "run/active", "run_id": run_id})
        broadcast(ev)

    def last_event(orch: StreamingOrchestrator) -> dict[str, Any] | None:
        events = orch.events.read() if orch.events else []
        return events[-1] if events else None

    def current_events() -> list[dict[str, Any]]:
        run_id = active_ref["id"]
        orch = live_orch_of(run_id)
        if orch is not None:
            return orch.events.read() if orch.events else []
        run_dir = selected_run_dir()
        return RunInspector(run_dir).events() if run_dir else []

    run_title_cache: dict[str, str] = {}

    def _run_title(rid: str) -> str:
        if rid in run_title_cache:
            return run_title_cache[rid]
        orch = live_orch_of(rid)
        if orch and orch.ctx and orch.ctx.envelope.user_prompt:
            title = " ".join(orch.ctx.envelope.user_prompt.split())[:80]
            run_title_cache[rid] = title
            return title
        run_dir = on_disk(rid)
        if run_dir:
            ev_path = run_dir / "events.jsonl"
            try:
                with ev_path.open("r", encoding="utf-8", errors="replace") as f:
                    for _ in range(25):
                        line = f.readline()
                        if not line:
                            break
                        ev = json.loads(line)
                        if ev.get("kind") == "turn/start":
                            msg = str((ev.get("data") or {}).get("message") or "").strip()
                            if msg:
                                title = " ".join(msg.split())[:80]
                                run_title_cache[rid] = title
                                return title
            except Exception:
                pass
        return ""

    def state_dict() -> dict[str, Any]:
        run_id = active_ref["id"]
        orch = live_orch_of(run_id)
        run_dir = selected_run_dir()
        inspector = RunInspector(run_dir) if run_dir and orch is None else None
        events = (
            orch.events.read()
            if orch and orch.events
            else inspector.events()
            if inspector
            else []
        )
        return {
            "ok": True,
            "run_id": run_id,
            "provider": (orch.settings if orch else settings).provider,
            "model": _model_of(orch.settings if orch else settings),
            "state": derive_state(events),
            "active_targets": orch.steerer.active_targets() if orch and orch.steerer else [],
            "roster": [
                {
                    "name": e.name,
                    "phase": e.phase,
                    "role_summary": e.role_summary,
                    "parallel_allowed": e.parallel_allowed,
                }
                for e in ROSTER
            ],
            "metrics": orch.get_metrics() if orch else inspector.metrics() if inspector else {},
            "auto_rerun": getattr(orch, "auto_rerun", False) if orch else False,
            "snapshots": list_snapshots(run_dir) if run_dir else [],
            "runs": (run_ids := all_run_ids()),
            "run_titles": {rid: t for rid in run_ids if (t := _run_title(rid))},
            "is_archived": orch is None and run_dir is not None,
            "threads": _merge_threads(events, orch),
            "tasks": derive_tasks(events),
            "board": _list_board_sections(run_dir),
            "stage_audits": _derive_stage_audits(events),
            "spikes": _derive_spikes(events),
            "config": _redacted_config(orch.settings if orch else settings),
        }

    def pick(model: str | None) -> StreamingOrchestrator:
        if model == "harness-orchestrator-local":
            return orchestrators.get("local") or spawn(
                "local", replace(settings, provider="local")
            )
        if model == "harness-orchestrator-ollama":
            return orchestrators.get("ollama") or spawn(
                "ollama", replace(settings, provider="ollama")
            )
        return orchestrators["default"]

    async def turn(
        orch: StreamingOrchestrator,
        user: str,
        *,
        mode: str = "auto",
        friction: bool | None = None,
        roots: list[Path] | None = None,
        auto_rerun: bool | None = None,
    ) -> AsyncIterator[str]:
        if user.startswith("/steer"):
            parts = user.split(maxsplit=2)
            target = parts[1] if len(parts) > 1 else "active"
            message = parts[2] if len(parts) > 2 else ""
            result = await orch.steer(target, message)
            ev = last_event(orch)
            if ev and ev.get("kind") == "steer":
                note(orch, ev)
            yield f"\n\n**steer → {target}** `{json.dumps(result, default=str)}`\n\n"
            return
        _maybe_forward(orch)
        stream = orch.send(
            user,
            roots=roots,
            auto_rerun=auto_rerun,
            friction_audit=friction,
        )
        async for ev in stream:
            note(orch, ev)
            if text := _frame(ev):
                yield text

    @app.get("/")
    def index() -> Any:
        dist_index = DIST_DIR / "index.html"
        if dist_index.is_file():
            return FileResponse(dist_index, media_type="text/html")
        return HTMLResponse(_SETUP_HTML)

    @app.get("/props")
    def props(model: str | None = None, autoload: bool = False) -> dict[str, Any]:
        return {
            "default_generation_settings": {
                "id": 0,
                "id_task": 0,
                "n_ctx": settings.context_window,
                "speculative": False,
                "is_processing": False,
                "params": {
                    "stream": True,
                    "temperature": 0.7,
                    "max_tokens": -1,
                    "reasoning_format": "auto",
                    "samplers": [],
                },
                "prompt": "",
                "next_token": {
                    "has_next_token": True,
                    "has_new_line": False,
                    "n_remain": 0,
                    "n_decoded": 0,
                    "stopping_word": "",
                },
            },
            "total_slots": 1,
            "model_path": _model_of(settings),
            "role": "model",
            "modalities": {"vision": False, "audio": False, "video": False},
            "chat_template": "",
            "chat_template_caps": {
                "reasoning_effort_levels": ["none", "minimal", "low", "medium", "high", "xhigh"]
            },
            "bos_token": "",
            "eos_token": "",
            "build_info": "research-harness-gateway",
        }

    @app.api_route("/v1/streams/lookup", methods=["GET", "POST"])
    def streams_lookup() -> list[Any]:
        return []

    @app.get("/tools")
    def tools() -> list[Any]:
        return []

    @app.get("/api/state")
    def api_state() -> dict[str, Any]:
        return state_dict()

    @app.get("/api/config")
    def api_config() -> dict[str, Any]:
        return {"ok": True, "config": _redacted_config(settings)}

    @app.post("/api/config")
    async def api_config_update(body: dict[str, Any]) -> dict[str, Any]:
        nonlocal settings, default_roots

        updates: dict[str, Any] = {}
        provider = body.get("provider", settings.provider)
        if not isinstance(provider, str) or not provider.strip():
            raise HTTPException(422, "provider must be a non-empty string")
        provider = provider.strip().lower()
        updates["provider"] = provider

        def _endpoint_key(name: str) -> str:
            if name == "local":
                return "local_url"
            if name == "ollama":
                return "ollama_url"
            return "openai_base_url"

        if any(k in body for k in ("base_url", "openai_base_url", "local_url", "ollama_url")):
            key = _endpoint_key(provider)
            val = body.get("base_url")
            if val is None:
                val = body.get(key)
            if val is not None:
                updates[key] = str(val)

        if body.get("clear_api_key"):
            updates["local_api_key" if provider == "local" else "openai_api_key"] = ""
        elif "api_key" in body:
            target = "local_api_key" if provider == "local" else "openai_api_key"
            updates[target] = str(body.get("api_key") or "")

        model_keys = ("model", "openai_model", "local_model", "ollama_model")
        if any(k in body for k in model_keys):
            raw = body.get("model")
            if raw is None:
                if provider == "local":
                    raw = body.get("local_model")
                elif provider == "ollama":
                    raw = body.get("ollama_model")
                else:
                    raw = body.get("openai_model")
            if raw is not None:
                raw = str(raw)
                if provider == "command-code":
                    _, clean, effort = split_model_spec(raw)
                    clean = clean or raw
                    updates["fast_model"] = clean
                    updates["model"] = clean
                    updates["auditor_model"] = clean
                    if effort:
                        updates["thinking_effort"] = effort
                elif provider == "local":
                    updates["local_model"] = raw
                elif provider == "ollama":
                    updates["ollama_model"] = raw
                else:
                    updates["openai_model"] = raw
                    updates["model"] = raw

        if "thinking_effort" in body:
            effort = str(body.get("thinking_effort") or "").strip().lower()
            if effort not in {"", *THINKING_EFFORTS}:
                raise HTTPException(422, f"invalid thinking_effort: {effort}")
            updates["thinking_effort"] = effort

        if "role_tiers" in body:
            raw = body.get("role_tiers")
            pairs = _parse_kv(raw)
            for role, tier in pairs.items():
                if tier.lower() not in TIERS:
                    raise HTTPException(422, f"invalid tier for role {role}: {tier}")
            updates["role_tiers"] = json.dumps(pairs) if isinstance(raw, dict) else str(raw or "")

        if "role_tool_budgets" in body:
            raw = body.get("role_tool_budgets")
            pairs = _parse_kv(raw)
            clean_budgets: dict[str, str] = {}
            for role, val_str in pairs.items():
                if not val_str:
                    continue
                try:
                    val = int(val_str)
                except ValueError as exc:
                    raise HTTPException(422, f"invalid tool budget for role {role}: {val_str}") from exc
                if val < 1:
                    raise HTTPException(422, f"tool budget for role {role} must be >= 1")
                clean_budgets[role] = str(val)
            updates["role_tool_budgets"] = (
                json.dumps(clean_budgets) if isinstance(raw, dict) else str(raw or "")
            )

        if "tier_models" in body:
            raw = body.get("tier_models")
            updates["tier_models"] = json.dumps(_parse_kv(raw)) if isinstance(raw, dict) else str(raw or "")

        for tier in TIERS:
            key = f"tier_{tier}"
            if key in body:
                updates[key] = str(body.get(key) or "")

        if "tier_efforts" in body:
            raw = body.get("tier_efforts")
            pairs = _parse_kv(raw)
            for tier, effort in pairs.items():
                if effort.lower() not in {"", *THINKING_EFFORTS}:
                    raise HTTPException(422, f"invalid effort for tier {tier}: {effort}")
            updates["tier_efforts"] = (
                json.dumps(pairs) if isinstance(raw, dict) else str(raw or "")
            )

        for flag in (
            "auto_rerun",
            "llm_audit",
            "enable_web_search",
            "enable_friction_audit",
        ):
            if flag in body:
                updates[flag] = bool(body.get(flag))

        for key in _INT_CONFIG:
            if key in body:
                try:
                    val = int(body[key])
                except (TypeError, ValueError):
                    raise HTTPException(422, f"{key} must be an integer")
                if val < (0 if key in {"max_reruns", "max_qa_impl_cycles"} else 1):
                    raise HTTPException(422, f"{key} out of range")
                updates[key] = val

        for key in _FLOAT_CONFIG:
            if key in body:
                try:
                    val = float(body[key])
                except (TypeError, ValueError):
                    raise HTTPException(422, f"{key} must be a number")
                if val <= 0:
                    raise HTTPException(422, f"{key} must be positive")
                updates[key] = val

        if "roots" in body:
            raw = body.get("roots")
            if not isinstance(raw, list) or not all(isinstance(r, str) for r in raw):
                raise HTTPException(422, "roots must be a list of strings")
            default_roots = list(raw)

        settings = replace(settings, **updates)

        endpoint_or_model = {
            "local_url",
            "ollama_url",
            "openai_base_url",
            "openai_model",
            "local_model",
            "ollama_model",
            "model",
            "fast_model",
            "auditor_model",
            "tier_fast",
            "tier_balanced",
            "tier_deep",
            "tier_models",
            "thinking_effort",
            "tier_efforts",
        }
        reset_idle = bool(endpoint_or_model & updates.keys())
        for orch in {id(o): o for o in orchestrators.values()}.values():
            keep = orch is orchestrators.get("local") or orch is orchestrators.get("ollama")
            next_settings = replace(orch.settings, **updates)
            if keep:
                next_settings = replace(next_settings, provider=orch.settings.provider)
            orch.settings = next_settings
            if "auto_rerun" in updates:
                orch.auto_rerun = bool(updates["auto_rerun"])
            if reset_idle and orch.ctx is None and orch._orch_session is not None:
                try:
                    await orch._orch_session.aclose()
                except Exception:
                    pass
                orch._orch_session = None

        broadcast({"kind": "config/updated", "config": _redacted_config(settings)})
        return {"ok": True, "config": _redacted_config(settings)}

    @app.get("/api/stream")
    async def api_stream(follow: bool = True) -> StreamingResponse:
        async def stream() -> AsyncIterator[str]:
            if not follow:
                yield _sse(
                    {"kind": "snapshot", "state": state_dict(), "events": current_events()}
                )
                return
            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)
            bus.add(queue)
            try:
                yield _sse(
                    {"kind": "snapshot", "state": state_dict(), "events": current_events()}
                )
                while True:
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    yield _sse(ev)
            finally:
                bus.discard(queue)

        return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)

    @app.post("/api/turn")
    async def api_turn(body: dict[str, Any]) -> dict[str, Any]:
        orch = pick(body.get("model"))
        mode = body.get("mode") or "auto"
        message = body.get("message") or ""
        if body.get("new_run") and orch.ctx is not None:
            await orch.aclose_sessions()
            orch.ctx = None
            orch.run_id = ""
        roots_raw = body.get("roots")
        roots = [
            Path(r) for r in (roots_raw if roots_raw is not None else default_roots)
        ]
        auto_rerun = body.get("auto_rerun")
        started = asyncio.Event()
        _maybe_forward(orch)

        async def work() -> None:
            try:
                async for _ in turn(
                    orch,
                    message,
                    mode=mode,
                    friction=body.get("friction_audit"),
                    roots=roots,
                    auto_rerun=auto_rerun,
                ):
                    if orch.run_id:
                        started.set()
            finally:
                started.set()

        task = asyncio.create_task(work())
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        try:
            await asyncio.wait_for(started.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            pass
        return {"ok": True, "run_id": orch.run_id, "mode": mode}

    @app.get("/runs/{run_id}/threads")
    def run_threads(run_id: str, name: str | None = None) -> dict[str, Any]:
        run_dir = run_dir_of(run_id)
        if run_dir is None:
            raise HTTPException(404, f"unknown run: {run_id}")
        orch = live_orch_of(run_id)
        events = (
            orch.events.read()
            if orch and orch.events
            else RunInspector(run_dir).events()
        )
        payload: dict[str, Any] = {
            "run_id": run_id,
            "is_archived": orch is None,
            "threads": _merge_threads(events, orch),
        }
        if name:
            filtered = [
                ev
                for ev in events
                if ev.get("agent") == name
                or (ev.get("data") or {}).get("name") == name
                or (ev.get("data") or {}).get("target") == name
            ]
            payload["thread"] = payload["threads"].get(name)
            payload["events"] = filtered
            payload["messages"] = _thread_messages(filtered)
        return payload

    @app.post("/runs/{run_id}/threads/{name}/steer")
    async def run_thread_steer(
        run_id: str, name: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        orch = live_orch_of(run_id)
        if orch is None:
            if on_disk(run_id) is not None:
                raise HTTPException(409, "run is archived (read-only)")
            raise HTTPException(404, f"unknown run: {run_id}")
        _maybe_forward(orch)
        message = body.get("message") or ""
        if name == "orchestrator":
            result = await orch.steer("orchestrator", message)
            return {"ok": True, "target": "orchestrator", "delivered": result}
        if orch.team is None:
            raise HTTPException(409, "no active team")
        thread = orch.team.threads.get(name)
        if thread is None:
            raise HTTPException(404, f"unknown thread: {name}")
        if thread.state in {"killed", "failed"} or thread.session is None:
            raise HTTPException(409, f"thread {name} is {thread.state}")
        if thread.state == "waiting":
            async def resume() -> None:
                try:
                    await orch.team.message(name, message)
                except Exception:
                    pass

            task = asyncio.create_task(resume())
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            return {"ok": True, "target": name, "delivered": "resumed"}
        result = await orch.team.message(name, message)
        return result if isinstance(result, dict) else {"ok": True, "result": result}

    @app.post("/runs/{run_id}/threads/{name}/kill")
    async def run_thread_kill(
        run_id: str, name: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        orch = live_orch_of(run_id)
        if orch is None:
            if on_disk(run_id) is not None:
                raise HTTPException(409, "run is archived (read-only)")
            raise HTTPException(404, f"unknown run: {run_id}")
        if name == "orchestrator":
            raise HTTPException(409, "kill the orchestrator with /abort")
        if orch.team is None:
            raise HTTPException(409, "no active team")
        if name not in orch.team.threads:
            raise HTTPException(404, f"unknown thread: {name}")
        _maybe_forward(orch)
        return await orch.team.kill(name)

    @app.get("/runs/{run_id}/tasks")
    def run_tasks(
        run_id: str, stage: str | None = None, status: str | None = None
    ) -> dict[str, Any]:
        run_dir = run_dir_of(run_id)
        if run_dir is None:
            raise HTTPException(404, f"unknown run: {run_id}")
        orch = live_orch_of(run_id)
        events = (
            orch.events.read()
            if orch and orch.events
            else RunInspector(run_dir).events()
        )
        items = derive_tasks(events)
        if stage:
            items = [t for t in items if str(t.get("stage", "")) == stage]
        if status:
            items = [t for t in items if str(t.get("status", "")) == status]
        return {"run_id": run_id, "is_archived": orch is None, "tasks": items}

    @app.get("/runs/{run_id}/board")
    def run_board(run_id: str) -> dict[str, Any]:
        run_dir = run_dir_of(run_id)
        if run_dir is None:
            raise HTTPException(404, f"unknown run: {run_id}")
        return {
            "run_id": run_id,
            "is_archived": live_orch_of(run_id) is None,
            "sections": _list_board_sections(run_dir),
        }

    @app.get("/runs/{run_id}/board/{stage}/{section:path}")
    def run_board_section(run_id: str, stage: str, section: str) -> PlainTextResponse:
        run_dir = run_dir_of(run_id)
        if run_dir is None:
            raise HTTPException(404, f"unknown run: {run_id}")
        if "\\" in stage or ":" in stage or "\\" in section or ":" in section:
            raise HTTPException(403, "path escapes board")
        if not stage or not section or ".." in Path(stage).parts or ".." in Path(section).parts:
            raise HTTPException(403, "path escapes board")
        leaf = section[:-3] if section.endswith(".md") else section
        if not leaf:
            raise HTTPException(404, "board section not found")
        root = (run_dir / "board").resolve()
        target = (root / stage / f"{leaf}.md").resolve()
        if not target.is_relative_to(root):
            raise HTTPException(403, "path escapes board")
        if not target.is_file():
            raise HTTPException(404, "board section not found")
        data = target.read_bytes()[:262144]
        return PlainTextResponse(
            data.decode("utf-8", errors="replace"),
            media_type="text/markdown; charset=utf-8",
        )

    @app.get("/runs/{run_id}/spikes")
    def run_spikes(run_id: str) -> dict[str, Any]:
        run_dir = run_dir_of(run_id)
        if run_dir is None:
            raise HTTPException(404, f"unknown run: {run_id}")
        orch = live_orch_of(run_id)
        events = (
            orch.events.read()
            if orch and orch.events
            else RunInspector(run_dir).events()
        )
        return {
            "run_id": run_id,
            "is_archived": orch is None,
            "spikes": _derive_spikes(events),
        }

    @app.get("/runs/{run_id}/files/{file_path:path}")
    def run_file(run_id: str, file_path: str) -> PlainTextResponse:
        run_dir = run_dir_of(run_id)
        if run_dir is None:
            raise HTTPException(404, f"unknown run: {run_id}")
        if "\\" in file_path or ":" in file_path or ".." in Path(file_path).parts:
            raise HTTPException(403, "path escapes workdir")
        root = (run_dir / "workdir").resolve()
        target = (root / file_path).resolve()
        if not target.is_relative_to(root):
            raise HTTPException(403, "path escapes workdir")
        if not target.is_file():
            raise HTTPException(404, "file not found")
        data = target.read_bytes()[:262144]
        return PlainTextResponse(data.decode("utf-8", errors="replace"))

    def _resolve_workdir_file(run_id: str, file_path: str) -> Path:
        run_dir = run_dir_of(run_id)
        if run_dir is None:
            raise HTTPException(404, f"unknown run: {run_id}")
        clean = str(file_path or "").strip().replace("\\", "/")
        if not clean or ":" in clean or ".." in Path(clean).parts:
            raise HTTPException(403, "path escapes workdir")
        root = (run_dir / "workdir").resolve()
        target = (root / clean).resolve()
        if not target.is_relative_to(root):
            raise HTTPException(403, "path escapes workdir")
        if not target.is_file():
            raise HTTPException(404, "file not found")
        return target

    @app.get("/runs/{run_id}/raw/{file_path:path}")
    def run_file_raw(run_id: str, file_path: str) -> FileResponse:
        return FileResponse(_resolve_workdir_file(run_id, file_path))

    @app.post("/runs/{run_id}/reveal")
    def run_file_reveal(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
        import os
        import subprocess
        import sys

        target = _resolve_workdir_file(run_id, str(body.get("path") or ""))
        if os.name == "nt":
            subprocess.Popen(["explorer", f"/select,{target}"])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target.parent)])
        return {"ok": True, "path": str(target)}

    @app.get("/v1/models")
    def models() -> dict[str, Any]:
        return {
            "object": "list",
            "data": [
                {"id": m, "object": "model", "created": 0, "owned_by": "research-harness"} for m in MODELS
            ],
        }

    @app.post("/v1/chat/completions")
    async def chat(body: dict[str, Any]) -> Any:
        user = next(
            (
                m.get("content") or ""
                for m in reversed(body.get("messages") or [])
                if m.get("role") == "user"
            ),
            "",
        )
        model = body.get("model") or MODELS[0]
        orch = pick(model)
        created, cid = int(time.time()), f"chatcmpl-{uuid.uuid4().hex[:12]}"

        def chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
            return {
                "id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }

        if not body.get("stream"):
            content = "".join([text async for text in turn(orch, user)])
            return {
                "id": cid, "object": "chat.completion", "created": created, "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }

        async def events() -> AsyncIterator[str]:
            yield _sse(chunk({"role": "assistant"}))
            async for text in turn(orch, user):
                yield _sse(chunk({"content": text}))
            yield _sse(chunk({}, "stop"))
            yield "data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream", headers=SSE_HEADERS)

    @app.post("/runs/{run_id}/steer")
    async def steer(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
        orch = find(run_id)
        _maybe_forward(orch)
        result = await orch.steer(body.get("target") or "active", body.get("message") or "")
        ev = last_event(orch)
        if ev and ev.get("kind") == "steer":
            broadcast(ev)
        return result

    @app.post("/runs/{run_id}/abort")
    async def abort(run_id: str, body: dict[str, Any]) -> list[str]:
        orch = find(run_id)
        _maybe_forward(orch)
        return await orch.abort(body.get("target") or "active")

    @app.post("/runs/{run_id}/approve")
    async def approve(run_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        orch = find(run_id)
        pending = orch.pending_rerun
        if not pending:
            return {"ok": False, "run_id": run_id, "error": "no pending rerun"}
        orch.pending_rerun = None
        body = body or {}
        note_text = str(body.get("note") or "").strip()
        stage = str(pending.get("from") or "")
        if stage:
            orch._stage_failures.pop(stage, None)
        if pending.get("qa_impl_limit"):
            orch._qa_impl_extra += 1
        if note_text:
            prompt = (
                f"User approved rerun{f' from stage {stage!r}' if stage else ''}. "
                f"Additional note: {note_text}"
            )
        elif stage:
            prompt = (
                f"User approved rerun from stage '{stage}'. "
                f"Proceed with the fix: {pending.get('fix_prompt') or 'resolve the audit defect'}"
            )
        else:
            prompt = "User approved continuation; proceed with fixing the pending stage."
        _maybe_forward(orch)
        if orch.events:
            ev = orch.events.append(
                "rerun/approved",
                phase=stage,
                agent="orchestrator",
                data={"from": stage, "note": note_text},
            )
            broadcast(ev)

        if orch.steerer and "orchestrator" in orch.steerer.active_targets():
            await orch.steer("orchestrator", prompt)
            return {"ok": True, "run_id": run_id, "delivered": "steered"}

        async def work() -> None:
            try:
                async for ev in orch.send(prompt):
                    note(orch, ev)
            except Exception:
                pass

        task = asyncio.create_task(work())
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return {"ok": True, "run_id": run_id}

    @app.post("/runs/{run_id}/decline")
    async def decline(run_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        orch = find(run_id)
        from_stage = str((orch.pending_rerun or {}).get("from") or "")
        orch.pending_rerun = None
        if orch.events:
            ev = orch.events.append(
                "rerun/declined",
                phase=from_stage,
                agent="orchestrator",
                data={"from": from_stage},
            )
            broadcast(ev)
        return {"ok": True, "run_id": run_id}

    @app.post("/runs/{run_id}/auto")
    async def auto(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
        enabled = bool(body.get("enabled"))
        if run_id != "default":
            orch = live_orch_of(run_id)
            if orch is None:
                if on_disk(run_id) is not None:
                    raise HTTPException(409, "run is archived (read-only)")
                raise HTTPException(404, f"unknown run: {run_id}")
        else:
            orch = orchestrators.get("default")
        if orch is not None:
            orch.auto_rerun = enabled
        if run_id == "default":
            orchestrators["default"].auto_rerun = enabled
        broadcast({"kind": "config/auto", "auto_rerun": enabled})
        return {"ok": True, "auto_rerun": enabled}

    @app.get("/runs/{run_id}/snapshots")
    def snapshots(run_id: str) -> dict[str, Any]:
        run_dir = run_dir_of(run_id)
        if run_dir is None:
            raise HTTPException(404, f"unknown run: {run_id}")
        return {"snapshots": list_snapshots(run_dir)}

    @app.get("/runs/{run_id}/diff")
    def diff(run_id: str, version: str | None = None) -> PlainTextResponse:
        run_dir = run_dir_of(run_id)
        if run_dir is None:
            raise HTTPException(404, f"unknown run: {run_id}")
        return PlainTextResponse(diff_snapshot(run_dir, run_dir / "workdir", version))

    @app.post("/runs/{run_id}/rollback")
    async def rollback(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
        orch = find(run_id)
        _maybe_forward(orch)
        try:
            result = orch.rollback(body.get("version") or "")
        except (KeyError, FileNotFoundError, ValueError):
            raise HTTPException(404, "snapshot not found")
        if isinstance(result, dict) and not result.get("ok", True):
            raise HTTPException(404, "snapshot not found")
        for ev in reversed(orch.events.read() if orch.events else []):
            if ev.get("kind") == "rollback":
                broadcast(ev)
                break
        return result

    @app.post("/api/select-run")
    async def select_run(body: dict[str, Any]) -> dict[str, Any]:
        run_id = body.get("run_id") or ""
        orch = live_orch_of(run_id)
        if orch is not None:
            active_ref.update(id=run_id, orch=orch)
        elif on_disk(run_id):
            active_ref.update(id=run_id)
        else:
            raise HTTPException(404, f"unknown run: {run_id}")
        broadcast({"kind": "run/active", "run_id": run_id})
        return state_dict()

    @app.get("/runs/{run_id}/artifacts")
    def artifacts(run_id: str) -> dict[str, Any]:
        orch = live_orch_of(run_id)
        if orch is not None:
            raw = orch.get_artifacts()
            canonical: dict[str, str] = {}
            for name, text in raw.items():
                fname = _ARTIFACT_FILES.get(str(name))
                if fname is None:
                    fname = str(name) if str(name).endswith(".md") else Path(str(name)).name
                canonical[fname] = text
            return {"artifacts": canonical, "files": orch.list_workdir_files()}
        run_dir = on_disk(run_id)
        if run_dir is None:
            raise HTTPException(404, f"unknown run: {run_id}")
        art_root = (run_dir / "artifacts").resolve()
        out: dict[str, str] = {}
        for name, path in RunInspector(run_dir).artifacts().items():
            fname = _ARTIFACT_FILES.get(str(name))
            if fname is None:
                fname = Path(str(path)).name
            target: Path | None = None
            try:
                resolved = Path(str(path)).resolve()
                if resolved.is_relative_to(art_root) and resolved.is_file():
                    target = resolved
            except (OSError, RuntimeError, ValueError):
                target = None
            if target is None:
                fallback = (art_root / fname).resolve()
                if fallback.is_relative_to(art_root) and fallback.is_file():
                    target = fallback
            if target is not None:
                out[fname] = target.read_text(encoding="utf-8", errors="replace")
        if art_root.is_dir():
            for path in sorted(art_root.glob("*.md")):
                resolved = path.resolve()
                if resolved.is_relative_to(art_root) and resolved.is_file():
                    out.setdefault(
                        resolved.name,
                        resolved.read_text(encoding="utf-8", errors="replace"),
                    )
        return {"artifacts": out, "files": workdir_files(run_dir / "workdir")}

    @app.get("/runs/{run_id}/metrics")
    def metrics(run_id: str) -> dict[str, Any]:
        orch = live_orch_of(run_id)
        if orch is not None:
            return orch.get_metrics()
        run_dir = on_disk(run_id)
        if run_dir is None:
            raise HTTPException(404, f"unknown run: {run_id}")
        return RunInspector(run_dir).metrics()

    @app.get("/runs/{run_id}/tracebacks")
    def tracebacks(run_id: str) -> list[dict[str, Any]]:
        orch = live_orch_of(run_id)
        if orch is not None:
            return orch.get_tracebacks()
        run_dir = on_disk(run_id)
        if run_dir is None:
            raise HTTPException(404, f"unknown run: {run_id}")
        return RunInspector(run_dir).tracebacks()

    @app.get("/runs/{run_id}/events")
    async def events(run_id: str, follow: bool = True) -> StreamingResponse:
        orch = live_orch_of(run_id)
        run_dir = run_dir_of(run_id)
        if orch is None and run_dir is None:
            raise HTTPException(404, f"unknown run: {run_id}")

        if orch is None:
            assert run_dir is not None

            async def archived_stream() -> AsyncIterator[str]:
                for ev in RunInspector(run_dir).events():
                    yield _sse(ev)

            return StreamingResponse(
                archived_stream(), media_type="text/event-stream", headers=SSE_HEADERS
            )

        log = orch.events
        _maybe_forward(orch)

        async def stream() -> AsyncIterator[str]:
            if log is None:
                return
            for ev in log.read():
                yield _sse(ev)
            if not follow:
                return
            queue = log.subscribe()
            try:
                while True:
                    yield _sse(await queue.get())
            finally:
                log.unsubscribe(queue)

        return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)

    @app.post("/runs/{run_id}/friction")
    async def friction(run_id: str) -> dict[str, Any]:
        orch = live_orch_of(run_id)
        if orch is not None:
            _maybe_forward(orch)
            return await orch.run_friction()
        run_dir = on_disk(run_id)
        if run_dir is None:
            raise HTTPException(404, f"unknown run: {run_id}")
        from ..audit.friction import run_friction_audit
        from ..observability.events import read_events
        from ..runtime.factory import make_session

        return await run_friction_audit(
            run_id,
            read_events(run_dir / "events.jsonl"),
            memory=memory,
            session_factory=session_factory or make_session,
            settings=settings,
        )

    @app.get("/{asset_path:path}")
    def spa_fallback(asset_path: str) -> Any:
        if "\\" in asset_path or ":" in asset_path:
            raise HTTPException(403, "path escapes ui")
        parts = [p for p in asset_path.split("/") if p]
        if any(p == ".." for p in parts):
            raise HTTPException(403, "path escapes ui")
        if asset_path in {
            "props",
            "props/",
            "tools",
            "tools/",
            "slots",
            "slots/",
            "tokenize",
            "tokenize/",
        } or any(
            asset_path == prefix.rstrip("/") or asset_path.startswith(prefix)
            for prefix in ("api/", "runs/", "v1/", "ui/")
        ):
            raise HTTPException(404, "not found")
        leaf = parts[-1] if parts else ""
        dist_index = DIST_DIR / "index.html"
        if dist_index.is_file():
            root = DIST_DIR.resolve()
            target = (root / asset_path).resolve()
            if not target.is_relative_to(root):
                raise HTTPException(403, "path escapes ui")
            if target.is_file():
                return FileResponse(target)
        if "." in leaf:
            raise HTTPException(404, "not found")
        if dist_index.is_file():
            return FileResponse(dist_index, media_type="text/html")
        return HTMLResponse(_SETUP_HTML)

    return app

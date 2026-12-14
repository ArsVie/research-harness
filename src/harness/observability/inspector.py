"""Read-only inspector over a run directory (events, artifacts, wire dumps)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .events import (
    derive_metrics,
    derive_messages,
    derive_state,
    derive_tasks,
    derive_threads,
    read_events,
)

__all__ = ["RunInspector"]


class RunInspector:
    def __init__(self, run_dir: Path) -> None:
        self.run_dir = Path(run_dir)

    def events(self) -> list[dict[str, Any]]:
        return read_events(self.run_dir / "events.jsonl")

    def timeline(self) -> list[dict[str, Any]]:
        out = []
        for e in self.events():
            d = e.get("data") or {}
            summary = next(
                (str(d[k])[:160] for k in ("text", "name", "message", "path", "prompt", "error") if d.get(k)),
                "",
            )
            out.append(
                {
                    "seq": e.get("seq"),
                    "ts": e.get("ts"),
                    "phase": e.get("phase", ""),
                    "agent": e.get("agent", ""),
                    "kind": e.get("kind", ""),
                    "summary": summary,
                }
            )
        return out

    def tracebacks(self) -> list[dict[str, Any]]:
        return [e.get("data") or {} for e in self.events() if e.get("kind") == "exception"]

    def artifacts(self) -> dict[str, str]:
        state = derive_state(self.events())
        root = self.run_dir / "artifacts"
        found = {p.name: str(p) for p in root.glob("*") if p.is_file()} if root.is_dir() else {}
        return {**found, **state["artifacts"]}

    def wire(self) -> list[dict[str, Any]]:
        return read_events(self.run_dir / "wire" / "index.jsonl")

    def metrics(self) -> dict[str, Any]:
        return derive_metrics(self.events())

    def tasks(self) -> list[dict[str, Any]]:
        return derive_tasks(self.events())

    def threads(self) -> dict[str, dict[str, Any]]:
        return derive_threads(self.events())

    def causal_chain(self, event_id: str) -> list[dict[str, Any]]:
        by_id = {e.get("id"): e for e in self.events()}
        chain: list[dict[str, Any]] = []
        seen: set[str] = set()
        cur = event_id
        while cur and cur in by_id and cur not in seen:
            seen.add(cur)
            e = by_id[cur]
            chain.append(
                {
                    "id": e.get("id"),
                    "seq": e.get("seq"),
                    "kind": e.get("kind", ""),
                    "phase": e.get("phase", ""),
                    "agent": e.get("agent", ""),
                }
            )
            cur = e.get("parent_id")
        chain.reverse()
        return chain

    def replay_messages(self, up_to_seq: int | None = None) -> list[dict[str, Any]]:
        events = self.events()
        if up_to_seq is not None:
            events = [e for e in events if (e.get("seq") or 0) <= up_to_seq]
        return derive_messages(events)

    def format_summary(self) -> str:
        state, metrics = derive_state(self.events()), self.metrics()
        lines = [
            f"run: {self.run_dir.name}",
            f"phase: {state['current_phase'] or '-'}  agents: {', '.join(state['active_agents']) or '-'}",
            f"phases: " + ", ".join(f"{k}={v['status']}" for k, v in state["phases"].items()),
            f"artifacts: {', '.join(state['artifacts']) or '-'}",
            f"ttft: {metrics['ttft_ms']}ms  total: {metrics['total_ms']}ms  tokens: {metrics['tokens']['total']}",
            f"counts: {json.dumps(metrics['counts'], sort_keys=True)}",
        ]
        pending = state.get("pending_rerun")
        if pending:
            lines.append(
                f"pending_rerun: {pending.get('from', '')} ({len(pending.get('violations') or [])} violation(s))"
            )
        if state.get("snapshots"):
            lines.append("snapshots: " + ", ".join(str(s.get("version", "")) for s in state["snapshots"]))
        if state.get("tasks"):
            lines.append(
                "tasks: " + ", ".join(
                    f"{t['id']}:{t['status']}({t['owner'] or t['stage']})" for t in state["tasks"]
                )
            )
        if state.get("threads"):
            lines.append(
                "threads: " + ", ".join(
                    f"{n}={t['state']}" for n, t in state["threads"].items()
                )
            )
        for err in state["errors"]:
            lines.append(f"error: {err.get('error_type', '?')}: {err.get('message', '')}".strip())
            chain = self.causal_chain(err["id"]) if err.get("id") else []
            if len(chain) > 1:
                lines.append("  cause: " + " -> ".join(f"{c['id']}({c['kind']})" for c in chain))
        return "\n".join(lines)

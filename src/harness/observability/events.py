"""Append-only event ledger + pure projections over the event stream."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

__all__ = [
    "EventLog",
    "read_events",
    "derive_state",
    "derive_messages",
    "derive_metrics",
    "derive_tasks",
    "derive_threads",
]

MAX_Q = 1000


def read_events(path: Path) -> list[dict[str, Any]]:
    """Read events.jsonl; a torn/partial trailing line is skipped, never fatal."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    out: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


class EventLog:
    def __init__(self, run_id: str, run_dir: Path) -> None:
        self.run_id = run_id
        self.path = Path(run_dir) / "events.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._seq = 0
        self._fh = self.path.open("a", encoding="utf-8", newline="\n")
        self._subs: set[asyncio.Queue[dict[str, Any]]] = set()

    def append(
        self,
        kind: str,
        *,
        phase: str = "",
        agent: str = "",
        data: dict[str, Any] | None = None,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        self._seq += 1
        ev = {
            "seq": self._seq,
            "id": f"{self.run_id}:{self._seq}",
            "ts": time.time(),
            "mono": time.monotonic(),
            "run_id": self.run_id,
            "phase": phase,
            "agent": agent,
            "kind": kind,
            "data": data or {},
            "parent_id": parent_id,
        }
        self._fh.write(json.dumps(ev, ensure_ascii=False, default=str) + "\n")
        self._fh.flush()
        for q in list(self._subs):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                pass
        return ev

    def read(self) -> list[dict[str, Any]]:
        return read_events(self.path)

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(MAX_Q)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subs.discard(q)

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.close()


def _tokens(d: dict[str, Any]) -> tuple[int, int]:
    src = d.get("stats") if isinstance(d.get("stats"), dict) else d
    t = src.get("tokens") if isinstance(src.get("tokens"), dict) else src
    return int(t.get("input") or t.get("input_tokens") or 0), int(
        t.get("output") or t.get("output_tokens") or 0
    )


def derive_state(events: list[dict[str, Any]]) -> dict[str, Any]:
    phases: dict[str, dict[str, Any]] = {}
    artifacts: dict[str, str] = {}
    active: dict[str, None] = {}
    errors: list[dict[str, Any]] = []
    snapshots: list[dict[str, Any]] = []
    pending_rerun: dict[str, Any] | None = None
    steers = reruns = 0
    current = ""
    for e in events:
        kind, phase, agent = e.get("kind", ""), e.get("phase", ""), e.get("agent", "")
        d = e.get("data") or {}
        if phase:
            p = phases.setdefault(phase, {"status": "pending", "attempts": 0, "agent": ""})
            if kind == "phase/start":
                p.update(status="running", attempts=p["attempts"] + 1, agent=agent or p["agent"])
                current = phase
            elif kind == "phase/end":
                p["status"] = "ok" if d.get("ok", True) else "failed"
                if current == phase:
                    current = ""
            elif kind == "spike":
                p.update(status="ok", attempts=p["attempts"] + 1, agent=agent or "experiment")
        if agent and kind == "agent/start":
            active[agent] = None
        elif agent and kind == "agent/end":
            active.pop(agent, None)
        if kind == "artifact":
            path = str(d.get("path") or "")
            name = d.get("name") or path.replace("\\", "/").rsplit("/", 1)[-1]
            if name:
                artifacts[name] = path
        elif kind == "steer":
            steers += 1
        elif kind == "rerun":
            reruns += 1
        elif kind == "exception":
            errors.append(
                {"id": e.get("id"), "phase": phase, "agent": agent, **d, "parent_id": e.get("parent_id")}
            )
        if kind == "snapshot":
            snapshots.append(
                {"version": d.get("version", ""), "reason": d.get("reason", ""), "files": d.get("files") or []}
            )
        if kind == "rerun/pending":
            pending_rerun = dict(d)
        elif kind in {"rerun", "rerun/approved", "rerun/declined"}:
            pending_rerun = None
        elif kind == "stage/audit" and d.get("ok"):
            if pending_rerun and pending_rerun.get("from") in {d.get("stage"), phase}:
                pending_rerun = None
        elif kind == "turn/start" and d.get("mode") == "task":
            pending_rerun = None
    return {
        "run_id": events[0].get("run_id", "") if events else "",
        "current_phase": current,
        "phases": phases,
        "artifacts": artifacts,
        "steers": steers,
        "reruns": reruns,
        "errors": errors,
        "active_agents": list(active),
        "pending_rerun": pending_rerun,
        "snapshots": snapshots,
        "tasks": derive_tasks(events),
        "threads": derive_threads(events),
    }


def derive_messages(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = []
    for e in events:
        kind, agent, d = e.get("kind", ""), e.get("agent", ""), e.get("data") or {}
        if kind == "turn/start":
            text = d.get("message") or d.get("text") or ""
            if text:
                msgs.append({"seq": e.get("seq"), "role": "user", "agent": agent or "user", "text": text})
        elif kind == "agent/start":
            msgs.append(
                {
                    "seq": e.get("seq"),
                    "role": "orchestrator" if agent == "orchestrator" else "expert",
                    "agent": agent,
                    "text": d.get("prompt") or "",
                }
            )
        elif kind == "chunk":
            text = d.get("text") or ""
            if not text:
                continue
            last = msgs[-1] if msgs else None
            if last and last.get("streaming") and last.get("agent") == agent:
                last["text"] += text
            else:
                msgs.append(
                    {
                        "seq": e.get("seq"),
                        "role": "orchestrator" if agent == "orchestrator" else "expert",
                        "agent": agent,
                        "text": text,
                        "streaming": True,
                    }
                )
    for m in msgs:
        m.pop("streaming", None)
    return msgs


def derive_tasks(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tasks: dict[str, dict[str, Any]] = {}
    for e in events:
        kind = e.get("kind", "")
        d = e.get("data") or {}
        tid = str(d.get("id") or "")
        if not tid:
            continue
        if kind == "task/create":
            tasks[tid] = {
                "id": tid,
                "stage": str(d.get("stage") or e.get("phase") or ""),
                "title": str(d.get("title") or ""),
                "owner": str(d.get("owner") or e.get("agent") or ""),
                "status": str(d.get("status") or "pending"),
                "depends_on": list(d.get("depends_on") or []),
                "attempt": int(d.get("attempt") or 1),
                "artifact": str(d.get("artifact") or ""),
                "notes": str(d.get("notes") or ""),
            }
        elif kind == "task/update" and tid in tasks:
            for key in ("status", "owner", "artifact", "stage", "title"):
                if d.get(key):
                    tasks[tid][key] = str(d[key])
            if d.get("attempt") is not None:
                tasks[tid]["attempt"] = int(d["attempt"])
            if d.get("notes"):
                tasks[tid]["notes"] = str(d["notes"])
    return list(tasks.values())


def derive_threads(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    threads: dict[str, dict[str, Any]] = {}
    for e in events:
        kind = e.get("kind", "")
        d = e.get("data") or {}
        if kind == "thread/state":
            name = str(d.get("name") or e.get("agent") or "")
            if not name:
                continue
            t = threads.setdefault(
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
            for key in ("role", "state", "task_id", "tier"):
                if d.get(key):
                    t[key] = str(d[key])
            if "owned_files" in d:
                t["owned_files"] = list(d.get("owned_files") or [])
            if "turns" in d:
                t["turns"] = int(d.get("turns") or 0)
        elif kind == "exception" and e.get("agent") in threads:
            threads[e["agent"]]["errors"] += 1
    return threads


def derive_metrics(events: list[dict[str, Any]]) -> dict[str, Any]:
    metrics: dict[str, Any] = {
        "ttft_ms": None,
        "total_ms": 0.0,
        "phase_durations_ms": {},
        "counts": {"steers": 0, "reruns": 0, "exceptions": 0, "audits": 0, "spikes": 0},
        "tokens": {"input": 0, "output": 0, "total": 0},
    }
    if not events:
        return metrics
    t0 = float(events[0].get("ts") or 0.0)
    metrics["total_ms"] = round((float(events[-1].get("ts") or t0) - t0) * 1000, 1)
    start = next((float(e["ts"]) for e in events if e.get("kind") == "turn/start"), t0)
    first_chunk = next((float(e["ts"]) for e in events if e.get("kind") == "chunk"), None)
    if first_chunk is not None:
        metrics["ttft_ms"] = round((first_chunk - start) * 1000, 1)
    counts, durations = metrics["counts"], metrics["phase_durations_ms"]
    open_at: dict[str, float] = {}
    for e in events:
        kind, phase, d = e.get("kind", ""), e.get("phase", ""), e.get("data") or {}
        ts = float(e.get("ts") or 0.0)
        key = {"steer": "steers", "rerun": "reruns", "exception": "exceptions",
               "audit/verdict": "audits", "spike": "spikes"}.get(kind)
        if key:
            counts[key] += 1
        if kind == "phase/start" and phase:
            open_at[phase] = ts
        elif kind == "phase/end" and phase in open_at:
            step = (ts - open_at.pop(phase)) * 1000
            durations[phase] = round(durations.get(phase, 0.0) + step, 1)
        if kind == "agent/end":
            i, o = _tokens(d)
            metrics["tokens"]["input"] += i
            metrics["tokens"]["output"] += o
    metrics["tokens"]["total"] = metrics["tokens"]["input"] + metrics["tokens"]["output"]
    return metrics

"""Event ledger, projections, wire dumps, tracebacks, inspector, and memory search."""

from __future__ import annotations

import json

from harness.memory.store import MemoryStore
from harness.observability.errors import ExpertExecutionError, capture_exception
from harness.observability.events import (
    EventLog,
    derive_metrics,
    derive_messages,
    derive_state,
    derive_tasks,
    derive_threads,
    read_events,
)
from harness.observability.inspector import RunInspector
from harness.observability.wire import WireDump


def test_event_log_append_torn_line_and_live_subscribe(tmp_path) -> None:
    log = EventLog("run-ev", tmp_path)
    queue = log.subscribe()
    try:
        first = log.append("turn/start", agent="orchestrator", data={"message": "hi"})
        assert first["id"] == "run-ev:1" and first["seq"] == 1
        live = queue.get_nowait()
        assert live["kind"] == "turn/start" and live["data"]["message"] == "hi"
        log.append("chunk", phase="planning", agent="planning", data={"text": "x"})
        assert log.read()[1]["kind"] == "chunk"
    finally:
        log.unsubscribe(queue)
        log.close()

    with (tmp_path / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write('{"seq": 3, "kind": "truncated"\n')
    events = read_events(tmp_path / "events.jsonl")
    assert [e["kind"] for e in events] == ["turn/start", "chunk"]
    assert read_events(tmp_path / "missing.jsonl") == []


def test_derive_state_messages_metrics() -> None:
    events = [
        {"seq": 1, "ts": 100.0, "kind": "turn/start", "agent": "orchestrator", "data": {"message": "hi"}},
        {"seq": 2, "ts": 100.5, "kind": "phase/start", "phase": "planning", "agent": "planning"},
        {"seq": 3, "ts": 101.0, "kind": "chunk", "agent": "planning", "data": {"text": "plan"}},
        {"seq": 4, "ts": 101.5, "kind": "artifact", "phase": "planning", "data": {"name": "plan.md", "path": "p"}},
        {"seq": 5, "ts": 102.0, "kind": "phase/end", "phase": "planning", "agent": "planning", "data": {"ok": True}},
        {"seq": 6, "ts": 102.2, "kind": "steer", "phase": "planning", "agent": "planning", "data": {"message": "focus"}},
        {"seq": 7, "ts": 102.5, "kind": "rerun", "phase": "implementation", "data": {"from": "implementation", "attempt": 1}},
        {"seq": 8, "ts": 103.0, "kind": "exception", "phase": "qa", "agent": "qa", "data": {"error_type": "Boom", "message": "bad"}},
        {"seq": 9, "ts": 103.5, "kind": "spike", "phase": "experiment", "data": {"spike_id": "s1"}},
        {"seq": 10, "ts": 104.0, "kind": "agent/end", "agent": "planning", "data": {"stats": {"tokens": {"input": 10, "output": 5}}}},
    ]
    state = derive_state(events)
    assert state["phases"]["planning"] == {"status": "ok", "attempts": 1, "agent": "planning"}
    assert state["artifacts"] == {"plan.md": "p"}
    assert (state["steers"], state["reruns"], len(state["errors"])) == (1, 1, 1)
    assert state["current_phase"] == ""

    messages = derive_messages(events)
    assert [(m["role"], m["text"]) for m in messages] == [("user", "hi"), ("expert", "plan")]

    metrics = derive_metrics(events)
    assert metrics["total_ms"] == 4000.0
    assert metrics["ttft_ms"] == 1000.0
    assert metrics["phase_durations_ms"] == {"planning": 1500.0}
    assert metrics["counts"] == {"steers": 1, "reruns": 1, "exceptions": 1, "audits": 0, "spikes": 1}
    assert metrics["tokens"] == {"input": 10, "output": 5, "total": 15}
    assert derive_metrics([])["total_ms"] == 0.0


def test_wire_dump_saves_verbatim_and_never_raises_on_bad_path(tmp_path) -> None:
    wire = WireDump(tmp_path / "wire")
    record = wire.save("planning", "planning", "the prompt", {"text": "reply", "n": 1})
    assert record["seq"] == 1 and record["agent"] == "planning"
    payload = json.loads((wire.wire_dir / record["file"]).read_text(encoding="utf-8"))
    assert payload["request"] == "the prompt" and payload["response"]["text"] == "reply"
    index = read_events(wire.wire_dir / "index.jsonl")
    assert index[0]["file"] == record["file"]

    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    assert WireDump(blocked).save("qa", "qa", "p", "r") == {}


def test_capture_exception_keeps_traceback_and_cause_chain() -> None:
    try:
        try:
            raise ValueError("inner")
        except ValueError as inner:
            raise ExpertExecutionError("outer", agent="qa", phase="qa") from inner
    except ExpertExecutionError as exc:
        captured = capture_exception(exc, agent="expert", phase="implementation")

    assert captured["error_type"] == "ExpertExecutionError"
    assert captured["message"] == "outer"
    assert captured["retryable"] is True
    assert "Traceback (most recent call last)" in captured["traceback"]
    assert "ValueError: inner" in captured["traceback"]
    assert "direct cause" in captured["traceback"]


def test_run_inspector_timeline_tracebacks_and_replay(tmp_path) -> None:
    log = EventLog("run-inspect", tmp_path)
    try:
        log.append("turn/start", agent="orchestrator", data={"message": "hi"})
        log.append("chunk", phase="planning", agent="planning", data={"text": "part1"})
        log.append("artifact", phase="planning", data={"name": "plan.md", "path": "p"})
        log.append("exception", phase="planning", agent="planning", data={"error_type": "Boom", "message": "bad"})
        log.append("chunk", phase="planning", agent="planning", data={"text": "part2"})
    finally:
        log.close()

    inspector = RunInspector(tmp_path)
    assert [t["kind"] for t in inspector.timeline()] == [
        "turn/start", "chunk", "artifact", "exception", "chunk"
    ]
    assert inspector.timeline()[2]["summary"] == "plan.md"
    assert [t["error_type"] for t in inspector.tracebacks()] == ["Boom"]
    assert inspector.replay_messages(up_to_seq=2)[-1]["text"] == "part1"
    assert inspector.replay_messages()[-1]["text"] == "part1part2"


def test_causal_chain_pending_rerun_and_snapshots_projection(tmp_path) -> None:
    log = EventLog("run-causal", tmp_path)
    try:
        id1 = log.append("turn/start", agent="orchestrator", data={"message": "hi"})["id"]
        id2 = log.append("phase/start", phase="implementation", agent="orchestrator", parent_id=id1)["id"]
        id3 = log.append("agent/start", phase="implementation", agent="implementation", parent_id=id2)["id"]
        id4 = log.append(
            "exception",
            phase="implementation",
            agent="implementation",
            data={"error_type": "Boom", "message": "bad"},
            parent_id=id3,
        )["id"]
        log.append("snapshot", agent="orchestrator", data={"version": "v1", "reason": "before change"})
        log.append(
            "rerun/pending",
            phase="implementation",
            agent="orchestrator",
            data={"from": "implementation", "violations": ["broken"]},
        )
        state = derive_state(log.read())
        assert state["pending_rerun"]["from"] == "implementation"
        assert state["snapshots"][0]["version"] == "v1"

        log.append("rerun/declined", phase="implementation", agent="orchestrator", data={})
        assert derive_state(log.read())["pending_rerun"] is None
    finally:
        log.close()

    inspector = RunInspector(tmp_path)
    assert [entry["id"] for entry in inspector.causal_chain(id4)] == [id1, id2, id3, id4]
    summary = inspector.format_summary()
    assert "cause:" in summary
    assert "snapshots: v1" in summary


def test_memory_store_fts5_search_and_read_only_inspection(tmp_path) -> None:
    db = tmp_path / "memory.db"
    store = MemoryStore(db)
    try:
        store.add("experiment", "run-1", "cache sizing", "bigger cache lowered latency", tags="spike")
        store.add("finding", "run-1", "parser bug", "tokenizer dropped unicode", tags="qa")
        hits = store.search("cache latency")
        assert hits and hits[0]["title"] == "cache sizing"
        assert store.search("cache", kind="finding") == []
    finally:
        store.close()

    reader = MemoryStore(db, read_only=True)
    try:
        assert reader.search("unicode")[0]["title"] == "parser bug"
        assert len(reader.recent()) == 2
    finally:
        reader.close()


def test_derive_tasks_threads_and_inspector_summary(tmp_path) -> None:
    log = EventLog("run-team", tmp_path)
    try:
        log.append(
            "task/create",
            phase="planning",
            agent="orchestrator",
            data={
                "id": "T1",
                "stage": "planning",
                "title": "Research API",
                "owner": "scout-web",
                "status": "pending",
                "depends_on": [],
                "attempt": 1,
                "artifact": "",
                "notes": "",
            },
        )
        log.append(
            "task/update",
            phase="planning",
            agent="scout-web",
            data={"id": "T1", "status": "done", "notes": "found docs", "attempt": 2},
        )
        log.append(
            "thread/state",
            phase="planning",
            agent="scout-web",
            data={
                "name": "scout-web",
                "role": "planning",
                "state": "running",
                "owned_files": [],
                "task_id": "T1",
                "tier": "fast",
                "turns": 0,
            },
        )
        log.append(
            "thread/state",
            phase="planning",
            agent="scout-web",
            data={
                "name": "scout-web",
                "role": "planning",
                "state": "waiting",
                "owned_files": [],
                "task_id": "T1",
                "tier": "fast",
                "turns": 1,
            },
        )
        log.append(
            "thread/state",
            phase="implementation",
            agent="impl-1",
            data={
                "name": "impl-1",
                "role": "implementation",
                "state": "killed",
                "owned_files": ["a.py"],
                "task_id": "T2",
                "tier": "balanced",
                "turns": 2,
            },
        )
        log.append(
            "board/write",
            phase="planning",
            agent="scout-web",
            data={"stage": "planning", "section": "web", "path": "board/planning/web.md", "chars": 42},
        )
        log.append(
            "stage/audit",
            phase="planning",
            agent="auditor",
            data={"stage": "planning", "ok": True, "deterministic_ok": True, "violations": [], "warnings": []},
        )
    finally:
        log.close()

    events = read_events(tmp_path / "events.jsonl")
    tasks = derive_tasks(events)
    assert len(tasks) == 1
    assert tasks[0]["id"] == "T1"
    assert tasks[0]["status"] == "done"
    assert tasks[0]["notes"] == "found docs"
    assert tasks[0]["attempt"] == 2

    threads = derive_threads(events)
    assert set(threads) == {"scout-web", "impl-1"}
    assert threads["scout-web"]["state"] == "waiting"
    assert threads["scout-web"]["turns"] == 1
    assert threads["impl-1"]["state"] == "killed"
    assert threads["impl-1"]["owned_files"] == ["a.py"]

    state = derive_state(events)
    assert state["tasks"] == tasks
    assert state["threads"] == threads

    inspector = RunInspector(tmp_path)
    assert inspector.tasks() == tasks
    assert inspector.threads() == threads
    summary = inspector.format_summary()
    assert ("T1" in summary) or ("tasks" in summary)
    assert ("scout-web" in summary) or ("threads" in summary)

"""Zero-mode CLI parsing, live event rendering, steering, board/threads, and memory recall."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

from rich.console import Console

import harness.tui.app as tui_app
from harness.config import Settings
from harness.memory.store import MemoryStore
from harness.orchestrator.engine import StreamingOrchestrator
from harness.runtime.factory import FakeSession
from harness.runtime.protocol import ToolCall
from harness.tui.app import _board, _threads, format_event, parse_command


def _tool(name: str, /, **args) -> ToolCall:
    return ToolCall(name, args)


def _tools(*calls: tuple[str, dict]) -> list[ToolCall]:
    return [ToolCall(n, a) for n, a in calls]


async def _drain(iterator):
    return [event async for event in iterator]


def _factory(responder, sessions=None, delay=0.0):
    def make(settings, *, role="", tools=None, tool_handler=None, **kwargs):
        session = FakeSession(responder, role=role, delay=delay, tools=tools, tool_handler=tool_handler)
        if sessions is not None:
            sessions[role] = session
        return session

    return make


def _settings(tmp_path: Path, **extra) -> Settings:
    return Settings(
        runs_dir=tmp_path / "runs",
        memory_db=tmp_path / "memory.db",
        enable_web_search=False,
        **extra,
    )


def test_parse_command_covers_5_slash_commands_and_zero_modes() -> None:
    assert parse_command("   ") == ("prompt", "", "")
    assert parse_command("build a cache") == ("prompt", "build a cache", "")
    assert parse_command("/steer impl-1 keep API stdlib-only") == (
        "steer",
        "impl-1",
        "keep API stdlib-only",
    )
    assert parse_command("/steer active") == ("steer", "active", "")
    assert parse_command("/threads") == ("threads", "", "")
    assert parse_command("/board") == ("board", "", "")
    assert parse_command("/board plan.md") == ("board", "plan.md", "")
    assert parse_command("/abort") == ("abort", "", "")
    assert parse_command("/quit") == ("quit", "", "")
    assert parse_command("/exit") == ("quit", "", "")
    assert parse_command("/help") == ("help", "", "")
    for raw in ("/ask why is it fast?", "/change add a flag", "/view plan", "/unknown argument"):
        assert parse_command(raw) == ("prompt", raw, "")


def test_format_event_renders_every_kind() -> None:
    tui_app._last_agent = ""
    assert format_event({"kind": "chunk", "agent": "orchestrator", "data": {"text": "hi"}}) == (
        "[orchestrator] hi"
    )
    assert format_event({"kind": "chunk", "agent": "orchestrator", "data": {"text": " there"}}) == " there"
    assert format_event({"kind": "chunk", "agent": "qa", "data": {"text": ""}}) is None
    assert format_event({"kind": "chunk", "agent": "qa", "data": {"text": "answer"}}) == "[qa] answer"

    assert "▶ prd" in format_event({"kind": "phase/start", "phase": "prd"})
    assert "● impl-1 (implementation) → running files: main.py" in format_event(
        {"kind": "thread/state", "data": {"name": "impl-1", "role": "implementation", "state": "running", "owned_files": ["main.py"]}}
    )
    assert "☐ T1 [planning] Scout" in format_event(
        {"kind": "task/create", "data": {"id": "T1", "stage": "planning", "title": "Scout"}}
    )
    assert "☑ T1 → done — ok" in format_event(
        {"kind": "task/update", "data": {"id": "T1", "status": "done", "notes": "ok"}}
    )
    assert "📋 board/planning/web.md" in format_event(
        {"kind": "board/write", "data": {"stage": "planning", "section": "web"}}
    )
    assert "⚖ implementation [det]: BLOCK" in format_event(
        {"kind": "stage/audit", "data": {"stage": "implementation", "deterministic_ok": False, "ok": False, "violations": ["syntax"]}}
    )
    assert "⚖ qa [llm]: PASS" in format_event(
        {"kind": "stage/audit", "data": {"stage": "qa", "deterministic_ok": True, "ok": True, "warnings": ["note"]}}
    )
    assert "> orchestrator: spawn_expert" in format_event(
        {"kind": "tool/call", "agent": "orchestrator", "data": {"name": "spawn_expert"}}
    )
    assert "📄 plan.md" in format_event({"kind": "artifact", "data": {"name": "plan.md"}})
    assert format_event({"kind": "spike", "data": {"spike_id": "s1", "summary": "energy"}}) == "\n⚗ s1 energy"
    assert "⏸ implementation blocked" in format_event({"kind": "rerun/pending", "data": {"from": "implementation"}})
    assert "↻ rerun from qa" in format_event({"kind": "rerun", "data": {"from": "qa"}})
    assert format_event({"kind": "steer", "data": {"target": "impl-1", "message": "focus"}}) == (
        "\n↪ steer impl-1: focus"
    )
    assert "📸 snapshot v1" in format_event({"kind": "snapshot", "data": {"version": "v1"}})
    assert "⏪ rolled back to v1" in format_event({"kind": "rollback", "data": {"version": "v1"}})
    assert "⑂ forked from run-1" in format_event({"kind": "fork", "data": {"source_run": "run-1"}})
    err = format_event(
        {
            "kind": "exception",
            "data": {
                "error_type": "Boom",
                "message": "bad",
                "traceback": "line-1\nline-2\nline-3\nline-4\nline-5\nline-6",
            },
        }
    )
    assert "✖ Boom: bad" in err and "line-6" in err and "line-1" not in err
    assert "🧭" in format_event({"kind": "friction/audit", "data": {"conclusion": "clean"}})
    assert "ok=False" in format_event({"kind": "audit/verdict", "data": {"ok": False, "violations": ["gap"]}})
    assert format_event({"kind": "unknown"}) is None


def test_zero_mode_conversation_task_clarification_change_and_board_cli(tmp_path) -> None:
    notes = tmp_path / "notes.md"
    notes.write_text("# Notes\nUse local notes store.\n", encoding="utf-8")
    impl_calls = {"n": 0}
    state = {"turn": 0, "step": 0}

    def responder(prompt: str, steers: list[str], role: str):
        if role == "research":
            return f"## Plan\nRead notes.\nPIVOTAL: notes exist -> {notes}"
        if role == "prd_spec":
            return f"# PRD\n## Requirements\n# Spec\n## API Interface\nPIVOTAL: plan applies -> {notes}"
        if role == "implementation":
            if "Explain how to run" in prompt:
                return "Run `python main.py` (see file:main.py)."
            if "## Tool Results" in prompt:
                return "Wrote main.py."
            impl_calls["n"] += 1
            ver = "v1" if impl_calls["n"] == 1 else "v2"
            return _tool("write", path="main.py", content=f"print('{ver}')")
        if role == "qa":
            return "QA verified main.py exit 0."
        if role == "auditor":
            return "PASS"
        if role == "orchestrator":
            if "## User Message\nHow do I run" in prompt:
                state["turn"], state["step"] = 2, 1
                return _tool("expert", action="message", name="impl", message="Explain how to run main.py")
            if "## User Message\nUpdate main.py" in prompt:
                state["turn"], state["step"] = 3, 1
                return _tool("run", action="snapshot", reason="before v2")
            if state["turn"] == 2:
                return "Run `python main.py` — implemented in file:main.py and planned in plan.md."
            if state["turn"] == 3:
                state["step"] += 1
                if state["step"] == 2:
                    return _tool("expert", action="message", name="impl", message="Change output to v2")
                if state["step"] == 3:
                    return _tool("write", target="artifact/implementation", content="Updated v2.\nSMOKE_CMD: python main.py")
                if state["step"] == 4:
                    return _tool("audit_stage", stage="implementation")
                return "Updated file:main.py to print v2 and verified exit 0."
            state["turn"] = 1
            state["step"] += 1
            if state["step"] == 1:
                return _tool("tasks", action="create", title="Plan notes tool", stage="planning", owner="planner")
            if state["step"] == 2:
                return _tools(
                    ("spawn_expert", {"role": "research", "name": "planner", "brief": "Plan", "task_id": "T1"}),
                    ("write", {"target": "board/planning/summary", "content": "Read notes.md"}),
                )
            if state["step"] == 3:
                return _tool("write", target="artifact/planning", content=f"## Plan\nPIVOTAL: notes exist -> {notes}")
            if state["step"] == 4:
                return _tools(
                    ("audit_stage", {"stage": "planning"}),
                    ("tasks", {"action": "update", "task_id": "T1", "status": "done"}),
                )
            if state["step"] == 5:
                return _tool("spawn_expert", role="prd_spec", name="prd", brief="PRD & Spec")
            if state["step"] == 6:
                return _tool("write", target="artifact/prd", content=f"# PRD\n## Requirements\nPIVOTAL: plan -> {notes}")
            if state["step"] == 7:
                return _tool("audit_stage", stage="prd")
            if state["step"] == 8:
                return _tool("write", target="artifact/spec", content=f"# Spec\n## API Interface\nPIVOTAL: plan -> {notes}")
            if state["step"] == 9:
                return _tool("audit_stage", stage="spec")
            if state["step"] == 10:
                return _tool("spawn_expert", role="implementation", name="impl", brief="Implement main.py")
            if state["step"] == 11:
                return _tool("write", target="artifact/implementation", content="Built.\nSMOKE_CMD: python main.py")
            if state["step"] == 12:
                return _tools(
                    ("audit_stage", {"stage": "implementation"}),
                    ("spawn_expert", {"role": "qa", "name": "qa-1", "brief": "Verify"}),
                )
            if state["step"] == 13:
                return _tool("write", target="artifact/qa", content="QA verified exit 0.")
            if state["step"] == 14:
                return _tool("audit_stage", stage="qa")
            return "Built the notes tool in file:main.py (plan in plan.md)."
        return "ok"

    orch = StreamingOrchestrator(_settings(tmp_path), session_factory=_factory(responder))
    try:
        task_events = asyncio.run(_drain(orch.send("Build a notes tool", roots=[notes])))
        kinds = {ev["kind"] for ev in task_events}
        assert {"chunk", "thread/state", "task/create", "board/write", "artifact", "stage/audit", "response/validation"} <= kinds
        assert all(e["data"]["ok"] for e in task_events if e["kind"] == "stage/audit")
        assert (orch.ctx.workdir / "main.py").read_text(encoding="utf-8").strip() == "print('v1')"

        rendered = io.StringIO()
        console = Console(file=rendered, width=200)
        _threads(orch, console)
        _board(orch, "", console)
        _board(orch, "plan.md", console)
        _board(orch, "main.py", console)
        out = rendered.getvalue()
        assert "planner" in out and "T1" in out and "notes tool" in out and "print('v1')" in out

        before = {k: orch.get_artifacts()[k] for k in ("planning", "prd", "spec")}
        q_events = asyncio.run(_drain(orch.send("How do I run the tool?")))
        validations = [e for e in q_events if e["kind"] == "response/validation"]
        assert validations and all(e["data"]["ok"] for e in validations)
        assert orch.team.threads["impl"].turns == 2
        answer = "".join(e["data"]["text"] for e in q_events if e["kind"] == "chunk" and e["agent"] == "orchestrator")
        assert "file:main.py" in answer

        c_events = asyncio.run(_drain(orch.send("Update main.py to print v2")))
        assert any(e["kind"] == "snapshot" for e in c_events)
        assert (orch.ctx.workdir / "main.py").read_text(encoding="utf-8").strip() == "print('v2')"
        assert {k: orch.get_artifacts()[k] for k in ("planning", "prd", "spec")} == before
        assert impl_calls["n"] == 2
        assert all(e["data"]["ok"] for e in c_events if e["kind"] == "stage/audit")
    finally:
        asyncio.run(orch.aclose())


def test_live_steering_expert_and_orchestrator_during_streaming_task(tmp_path) -> None:
    sessions: dict[str, FakeSession] = {}
    step = {"n": 0}

    def responder(prompt: str, steers: list[str], role: str):
        if role == "implementation":
            if "## Tool Results" in prompt:
                return "Implemented main.py across 14 steps cleanly and verified output."
            body = "\n".join(f"print('step {i}')" for i in range(14))
            return (
                "Writing main.py step by step with standard library only so everything streams.\n",
                [_tool("write", path="main.py", content=body)],
            )
        if role == "auditor":
            return "PASS"
        if role == "orchestrator":
            step["n"] += 1
            if step["n"] == 1:
                return _tool("spawn_expert", role="implementation", name="impl-1", brief="Write main.py")
            if step["n"] == 2:
                return _tool("write", target="artifact/implementation", content="Built.\nSMOKE_CMD: python main.py")
            if step["n"] == 3:
                return _tool("audit_stage", stage="implementation")
            return "Done building main.py."
        return "ok"

    from dataclasses import replace

    orch = StreamingOrchestrator(
        replace(_settings(tmp_path), enforce_stages=False),
        session_factory=_factory(responder, sessions, delay=0.04),
    )
    steered = {"done": False}

    async def scenario() -> list[dict]:
        events = []
        async for ev in orch.send("Build a widget", roots=[]):
            events.append(ev)
            if ev["kind"] == "chunk" and ev["agent"] == "impl-1" and not steered["done"]:
                live = await orch.steer("impl-1", "keep stdlib only")
                orch_steer = await orch.steer("orchestrator", "keep output compact")
                assert live == {"ok": True, "target": "impl-1", "delivered": "live"}
                assert orch_steer["ok"] is True and orch_steer["target"] == "orchestrator"
                steered["done"] = True
        return events

    try:
        events = asyncio.run(scenario())
        assert steered["done"]
        assert "keep stdlib only" in sessions["implementation"].steers
        assert "keep output compact" in sessions["orchestrator"].steers
        steer_events = [e for e in events if e["kind"] == "steer"]
        targets = {e["data"]["target"] for e in steer_events}
        assert {"impl-1", "orchestrator"} <= targets
        assert all(e["data"]["ok"] for e in events if e["kind"] == "stage/audit")
    finally:
        asyncio.run(orch.aclose())


def test_friction_audit_registers_conclusions_and_next_run_recalls_them(tmp_path) -> None:
    seen_prompts: list[str] = []

    def make_responder():
        step = {"n": 0}

        def responder(prompt: str, steers: list[str], role: str):
            if role == "orchestrator":
                seen_prompts.append(prompt)
                step["n"] += 1
                if step["n"] == 1:
                    return _tool("spawn_expert", role="implementation", name="impl", brief="Build main.py")
                if step["n"] == 2:
                    return _tool("write", target="artifact/implementation", content="Built.\nSMOKE_CMD: python main.py")
                if step["n"] == 3:
                    return _tool("audit_stage", stage="implementation")
                return "Widget built in main.py."
            if role == "implementation":
                if "## Tool Results" in prompt:
                    return "Wrote main.py."
                return _tool("write", path="main.py", content="print('ok')")
            if role == "friction":
                return "- friction: widget needs steering\n- worked: widget pipeline\n- worked: audits"
            return "PASS"

        return responder

    memory = MemoryStore(tmp_path / "memory.db")
    try:
        first = StreamingOrchestrator(
            _settings(tmp_path, enable_friction_audit=True),
            session_factory=_factory(make_responder()),
            memory=memory,
        )
        try:
            first_events = asyncio.run(_drain(first.send("Build a widget", roots=[])))
        finally:
            asyncio.run(first.aclose())
        assert any(e["kind"] == "friction/audit" for e in first_events)
        assert memory.search("widget")
        assert {row["kind"] for row in memory.recent()} == {"friction", "conclusion"}

        seen_prompts.clear()
        second = StreamingOrchestrator(
            _settings(tmp_path),
            session_factory=_factory(make_responder()),
            memory=memory,
        )
        try:
            second_events = asyncio.run(_drain(second.send("Build a widget", roots=[])))
        finally:
            asyncio.run(second.aclose())
        recalled = [e for e in second_events if e["kind"] == "memory/recalled"]
        assert recalled and recalled[0]["data"]["chars"] > 0
        assert seen_prompts and "Recent Workflow Lessons" in seen_prompts[0]
    finally:
        memory.close()

"""Streaming orchestration loop, native tools, /swarm team guards, spikes, audits, hooks, steering."""

from __future__ import annotations

import asyncio
import json

import pytest

from harness.cli import _parser, _settings
from harness.config import (
    DEFAULT_PROVIDER_TIERS,
    DEFAULT_ROLE_TIERS,
    Settings,
    escalate_tier,
    resolve_model,
    resolve_model_spec,
    resolve_role_model,
    resolve_role_tier,
)
from harness.experiments.hashing import repro_key
from harness.experiments.runner import ExperimentRunner, SpikeSpec
from harness.hooks.registry import HOOK_POINTS, HookRegistry
from harness.memory.store import MemoryStore
from harness.observability.events import EventLog
from harness.observability.wire import WireDump
from harness.orchestrator.board import SharedBoard
from harness.orchestrator.engine import STAGE_ORDER, StreamingOrchestrator
from harness.orchestrator.steer import SteeringHub
from harness.orchestrator.tasks import TaskTracker
from harness.orchestrator.team import TeamManager
from harness.orchestrator.tools import (
    ORCHESTRATOR_TOOLS,
    expert_exclude_tools,
    expert_extra_builtins,
    expert_tools,
)
from harness.phases.base import EXPERTS_BY_NAME, RunContext, RunEnvelope
from harness.runtime.factory import FakeSession, make_session
from harness.runtime.pi_rpc import PiRPCSession
from harness.runtime.protocol import ToolCall


def _tool(name: str, /, **args) -> ToolCall:
    return ToolCall(name, args)


def _tools(*calls: tuple[str, dict]) -> list[ToolCall]:
    return [ToolCall(n, a) for n, a in calls]


def _factory(responder, *, models: list[tuple[str, str | None]] | None = None):
    def make(settings, *, role="", model=None, tools=None, tool_handler=None, **kwargs):
        if models is not None:
            models.append((role, model))
        return FakeSession(responder, role=role, tools=tools, tool_handler=tool_handler)

    return make


async def _drain(iterator):
    return [event async for event in iterator]


def _ctx(tmp_path, responder, *, run_id="ctx-run"):
    settings = Settings(
        runs_dir=tmp_path / "runs",
        memory_db=tmp_path / "memory.db",
        enable_web_search=False,
        auto_rerun=True,
    )
    run_dir = tmp_path / "run"
    workdir = run_dir / "workdir"
    workdir.mkdir(parents=True, exist_ok=True)
    events = EventLog(run_id, run_dir)
    memory = MemoryStore(settings.memory_db)
    return RunContext(
        envelope=RunEnvelope(run_id, "Build a widget"),
        settings=settings,
        run_dir=run_dir,
        workdir=workdir,
        events=events,
        wire=WireDump(run_dir / "wire"),
        hooks=HookRegistry(),
        memory=memory,
        steerer=SteeringHub(events),
        session_factory=_factory(responder),
        artifacts={},
        known_sources=set(),
        spike_summaries=[],
        evidence_block="",
    )


def _close(ctx) -> None:
    ctx.events.close()
    ctx.memory.close()


def test_orchestrator_parallel_scouts_single_prd_disjoint_impl_and_stage_audits(tmp_path) -> None:
    in_flight = {"planning": 0, "max_planning": 0}
    prd_turns = {"n": 0}
    step = {"n": 0}

    async def responder(prompt: str, steers: list[str], role: str):
        if role == "research":
            in_flight["planning"] += 1
            in_flight["max_planning"] = max(in_flight["max_planning"], in_flight["planning"])
            await asyncio.sleep(0.03)
            in_flight["planning"] -= 1
            if "## Tool Results" not in prompt:
                section = "web" if "Scout web" in prompt else "files"
                return _tool(
                    "board",
                    action="write",
                    stage="planning",
                    section=section,
                    content="Findings\nPIVOTAL: grounded -> https://example.com",
                )
            return "Scout findings written."
        if role == "prd_spec":
            prd_turns["n"] += 1
            if prd_turns["n"] == 1:
                return "# PRD\n## Requirements\nBuild widget."
            return "# Spec\n## API Interface\nFunction value() returns 42."
        if role == "implementation":
            if "## Tool Results" in prompt:
                return "Implemented module."
            if "mod_a.py" in prompt:
                return _tool("write", path="mod_a.py", content="def value():\n    return 42")
            return _tool(
                "write",
                path="test_mod.py",
                content="import mod_a\nassert mod_a.value() == 42\nprint('ok')",
            )
        if role == "qa":
            return "QA verified test_mod.py exit 0."
        if role == "auditor":
            return "PASS"
        if role == "orchestrator":
            step["n"] += 1
            n = step["n"]
            if n == 1:
                return _tool("tasks", action="create", title="Research", stage="planning", owner="scout-web")
            if n == 2:
                return (
                    "Starting parallel research.\n",
                    _tools(
                        ("spawn_expert", {"role": "research", "name": "scout-web", "brief": "Scout web", "task_id": "T1"}),
                        ("spawn_expert", {"role": "research", "name": "scout-files", "brief": "Scout files"}),
                    ),
                )
            if n == 3:
                return _tool(
                    "write",
                    target="artifact/planning",
                    content="## Plan\nPIVOTAL: grounded -> https://example.com",
                )
            if n == 4:
                return _tools(
                    ("audit_stage", {"stage": "planning"}),
                    ("tasks", {"action": "update", "task_id": "T1", "status": "done", "notes": "both scouts complete"}),
                )
            if n == 5:
                return _tool("spawn_expert", role="prd_spec", name="prd", brief="Write PRD")
            if n == 6:
                return _tool("write", target="artifact/prd", content="# PRD\n## Requirements\nBuild widget.")
            if n == 7:
                return _tools(
                    ("audit_stage", {"stage": "prd"}),
                    ("expert", {"action": "message", "name": "prd", "message": "Now write technical spec."}),
                )
            if n == 8:
                return _tool("write", target="artifact/spec", content="# Spec\n## API Interface\nFunction value().")
            if n == 9:
                return _tool("audit_stage", stage="spec")
            if n == 10:
                return _tools(
                    ("spawn_expert", {"role": "implementation", "name": "impl-a", "brief": "Write mod_a.py", "owned_files": ["mod_a.py"]}),
                    ("spawn_expert", {"role": "implementation", "name": "impl-b", "brief": "Write test_mod.py", "owned_files": ["test_mod.py"]}),
                )
            if n == 11:
                return _tool("write", target="artifact/implementation", content="Built MVP.\nSMOKE_CMD: python test_mod.py")
            if n == 12:
                return _tools(
                    ("audit_stage", {"stage": "implementation"}),
                    ("spawn_expert", {"role": "qa", "name": "qa-1", "brief": "Verify MVP"}),
                )
            if n == 13:
                return _tool("write", target="artifact/qa", content="QA verified exit 0.")
            if n == 14:
                return _tool("audit_stage", stage="qa")
            return "Completed all stages cleanly: plan.md, prd.md, spec.md, mod_a.py, test_mod.py, qa.md."
        return "ok"

    settings = Settings(
        runs_dir=tmp_path / "runs",
        memory_db=tmp_path / "memory.db",
        enable_web_search=False,
        auto_rerun=True,
    )
    orch = StreamingOrchestrator(settings, session_factory=_factory(responder))
    try:
        events = asyncio.run(_drain(orch.send("Build a widget", roots=[])))
        assert in_flight["max_planning"] == 2
        assert prd_turns["n"] == 2
        assert orch.team is not None and orch.team.threads["prd"].turns == 2
        stage_audits = [e for e in events if e["kind"] == "stage/audit"]
        assert [e["data"]["stage"] for e in stage_audits] == list(STAGE_ORDER)
        assert all(e["data"]["ok"] for e in stage_audits)
        assert {"mod_a.py", "test_mod.py"} <= set(orch.list_workdir_files())
        assert orch.get_tasks()[0]["status"] == "done"
        assert {s["section"] for s in orch.get_board().list_sections()} == {"web", "files"}
        orch_prose = "".join(
            e["data"]["text"] for e in events if e["kind"] == "chunk" and e["agent"] == "orchestrator"
        )
        assert "mod_a.py" in orch_prose
    finally:
        asyncio.run(orch.aclose())


def test_team_guards_single_prd_spec_and_disjoint_owned_files(tmp_path) -> None:
    def responder(prompt: str, steers: list[str], role: str):
        if role == "implementation":
            if "## Tool Results" in prompt:
                return "Done."
            return _tools(
                ("write", {"path": "a.py", "content": "x = 1"}),
                ("write", {"path": "forbidden.py", "content": "y = 2"}),
            )
        return "# PRD\n## Requirements\nOK."

    ctx = _ctx(tmp_path, responder, run_id="team-guards")
    board = SharedBoard(ctx.run_dir, ctx.events)
    tasks = TaskTracker(ctx.events)
    team = TeamManager(ctx, board, tasks)

    async def scenario() -> None:
        batch = await team.spawn_many([
            {"role": "prd_spec", "name": "p1", "brief": "PRD"},
            {"role": "prd_spec", "name": "p2", "brief": "PRD 2"},
        ])
        assert batch[0]["ok"] is True
        assert batch[1]["ok"] is False and "single-agent" in batch[1]["error"]

        seq = await team.spawn("prd_spec", "p2", "PRD 2")
        assert seq["ok"] is False and "single-agent" in seq["error"]

        killed = await team.kill("p1")
        assert killed["ok"] is True and team.threads["p1"].state == "killed"

        fresh = await team.spawn("prd_spec", "p2", "Fresh PRD")
        assert fresh["ok"] is True and team.threads["p2"].turns == 1

        overlap = await team.spawn_many([
            {"role": "implementation", "name": "i1", "brief": "write", "owned_files": ["a.py"]},
            {"role": "implementation", "name": "i2", "brief": "write", "owned_files": ["a.py", "b.py"]},
        ])
        assert overlap[0]["ok"] is True
        assert overlap[1]["ok"] is False and "disjoint" in overlap[1]["error"]
        assert "a.py" in overlap[0]["files_written"]
        assert "forbidden.py" in overlap[0]["files_rejected"]
        assert (ctx.workdir / "a.py").is_file()
        assert not (ctx.workdir / "forbidden.py").exists()
        await team.aclose_all()

    try:
        asyncio.run(scenario())
    finally:
        _close(ctx)


def test_tiers_message_expert_vs_kill_respawn_escalation(tmp_path, monkeypatch) -> None:
    base = Settings(provider="command-code")
    assert resolve_role_tier(base, "orchestrator") == "deep"
    assert resolve_role_tier(base, "auditor") == "deep"
    assert resolve_role_tier(base, "prd_spec") == "deep"
    assert resolve_role_tier(base, "prd") == "deep"
    assert resolve_role_tier(base, "spec") == "deep"
    assert resolve_role_tier(base, "implementation") == "balanced"
    assert resolve_role_tier(base, "qa") == "balanced"
    assert resolve_role_tier(base, "experiment") == "balanced"
    assert resolve_role_tier(base, "research") == "fast"
    assert DEFAULT_ROLE_TIERS["experiment"] == "balanced"
    assert all("flash-fast" not in m for m in DEFAULT_PROVIDER_TIERS["command-code"].values())

    assert escalate_tier("fast") == "balanced"
    assert escalate_tier("balanced") == "deep"
    assert escalate_tier("deep") == "deep"
    assert resolve_model(base, "fast") != resolve_model(base, "deep")
    assert resolve_model(Settings(provider="command-code", tier_deep="custom/deep:high"), "deep") == "custom/deep@high"

    custom = Settings(
        provider="command-code",
        role_tiers="research=balanced,orchestrator=balanced",
        tier_models="fast=custom/f,balanced=custom/b,deep=custom/d",
    )
    assert resolve_role_model(custom, "research") == ("balanced", "custom/b")
    assert resolve_role_model(custom, "orchestrator") == ("balanced", "custom/b")
    assert resolve_role_model(custom, "auditor") == ("deep", "custom/d")

    monkeypatch.setenv("HARNESS_ROLE_TIERS", '{"qa":"deep"}')
    monkeypatch.setenv("HARNESS_TIER_MODELS", "deep=env/deep-model")
    ns = _parser().parse_args(["tui", "--role-tier", "research=balanced", "--tier-model", "balanced=cli/bal"])
    cli_cfg = _settings(ns)
    assert resolve_role_tier(cli_cfg, "research") == "balanced"
    assert resolve_model(cli_cfg, "balanced") == "cli/bal"
    assert resolve_model(cli_cfg, "deep") == "env/deep-model"

    models: list[tuple[str, str | None]] = []
    step = {"n": 0}

    def responder(prompt: str, steers: list[str], role: str):
        if role == "implementation":
            if "## Tool Results" in prompt:
                return "Wrote main.py."
            return _tool("write", path="main.py", content="print('ok')")
        if role == "orchestrator":
            step["n"] += 1
            if step["n"] == 1:
                return _tool("spawn_expert", role="implementation", name="impl-1", brief="Write main.py")
            if step["n"] == 2:
                return _tool("expert", action="message", name="impl-1", message="Add docstring")
            if step["n"] == 3:
                return _tool("expert", action="kill", name="impl-1")
            if step["n"] == 4:
                return _tool("spawn_expert", role="implementation", name="impl-2", brief="Fresh rewrite", tier="deep")
            return "Respawned impl-2 cleanly at deep tier."
        return "PASS"

    settings = Settings(
        provider="command-code",
        runs_dir=tmp_path / "runs",
        memory_db=tmp_path / "memory.db",
        enable_web_search=False,
        enforce_stages=False,
    )
    orch = StreamingOrchestrator(settings, session_factory=_factory(responder, models=models))
    try:
        asyncio.run(_drain(orch.send("Build main.py")))
        threads = orch.team.threads
        assert threads["impl-1"].state == "killed"
        assert threads["impl-1"].turns == 2
        assert threads["impl-2"].state == "waiting"
        assert threads["impl-2"].turns == 1
        assert threads["impl-2"].tier == "deep"
        orch_models = [m for r, m in models if r == "orchestrator"]
        assert orch_models == [resolve_model(settings, "deep")]
        impl_models = [m for r, m in models if r == "implementation"]
        assert impl_models == [resolve_model(settings, "balanced"), resolve_model(settings, "deep")]
    finally:
        asyncio.run(orch.aclose())


def test_stage_audit_deterministic_vs_semantic_approval_and_stuck_guard(tmp_path) -> None:
    auditor_calls = {"n": 0}
    impl_calls = {"n": 0}
    step = {"n": 0}

    def responder(prompt: str, steers: list[str], role: str):
        if role == "implementation":
            if "## Tool Results" in prompt:
                return "Wrote main.py."
            impl_calls["n"] += 1
            code = "def broken(:" if impl_calls["n"] == 1 else "print('ok')"
            return _tool("write", path="main.py", content=code)
        if role == "auditor":
            auditor_calls["n"] += 1
            return "BLOCK | missing --flag CLI option | FIX: add --flag argument to main.py"
        if role == "orchestrator":
            step["n"] += 1
            if step["n"] == 1:
                return _tool("spawn_expert", role="implementation", name="impl", brief="Write main.py")
            if step["n"] == 2:
                return _tool("write", target="artifact/implementation", content="Built.\nSMOKE_CMD: python main.py")
            if step["n"] == 3:
                return _tool("audit_stage", stage="implementation")
            if step["n"] == 4:
                assert '"deterministic_ok": false' in prompt
                assert '"requires_user_approval": false' in prompt
                return _tool("expert", action="message", name="impl", message="Fix syntax error")
            if step["n"] == 5:
                return _tool("audit_stage", stage="implementation")
            if step["n"] == 6:
                assert '"deterministic_ok": true' in prompt
                assert '"requires_user_approval": true' in prompt
                return "Auditor found a semantic issue in main.py; awaiting your approval to fix."
        return "ok"

    settings = Settings(
        runs_dir=tmp_path / "runs",
        memory_db=tmp_path / "memory.db",
        enable_web_search=False,
        enforce_stages=False,
        auto_rerun=False,
    )
    orch = StreamingOrchestrator(settings, session_factory=_factory(responder))
    try:
        events = asyncio.run(_drain(orch.send("Build a CLI tool")))
        assert auditor_calls["n"] == 1
        assert orch.pending_rerun is not None
        assert orch.pending_rerun["from"] == "implementation"
        assert any(e["kind"] == "rerun/pending" for e in events)
    finally:
        asyncio.run(orch.aclose())

    stuck_step = {"n": 0}
    saw_stuck = {"ok": False}

    def stuck_responder(prompt: str, steers: list[str], role: str):
        if role == "implementation":
            if "## Tool Results" in prompt:
                return "Wrote."
            return _tool("write", path="main.py", content="def broken(:")
        if role == "orchestrator":
            stuck_step["n"] += 1
            if stuck_step["n"] == 1:
                return _tool("spawn_expert", role="implementation", name="impl", brief="Write main.py")
            if stuck_step["n"] == 2:
                return _tool("write", target="artifact/implementation", content="Built.")
            if stuck_step["n"] == 3:
                return _tool("audit_stage", stage="implementation")
            if stuck_step["n"] == 4:
                return _tool("audit_stage", stage="implementation")
            if '"stuck": true' in prompt and '"recommended_tier": "deep"' in prompt:
                saw_stuck["ok"] = True
            return "Stuck on syntax error; escalating to user."
        return "PASS"

    stuck = StreamingOrchestrator(
        Settings(runs_dir=tmp_path / "stuck", memory_db=tmp_path / "stuck.db", enable_web_search=False, auto_rerun=True),
        session_factory=_factory(stuck_responder),
    )
    try:
        asyncio.run(_drain(stuck.send("Build a CLI tool")))
        assert saw_stuck["ok"] is True
        assert stuck.pending_rerun is not None and stuck.pending_rerun["stuck"] is True
    finally:
        asyncio.run(stuck.aclose())


def test_snapshots_diff_rollback_wire_replay_and_fork(tmp_path) -> None:
    turn = {"n": 0}
    step = {"n": 0}

    def responder(prompt: str, steers: list[str], role: str):
        if role == "research":
            return "## Plan\nPIVOTAL: local -> inference(prompt): ok"
        if role == "prd_spec":
            return "# PRD\n## Requirements\n# Spec\n## API Interface\nPrint version."
        if role == "implementation":
            if "## Tool Results" in prompt:
                return "Wrote main.py."
            ver = "v1" if turn["n"] == 1 else "v2"
            return _tool("write", path="main.py", content=f"print('{ver}')")
        if role == "qa":
            return "QA verified exit 0."
        if role == "auditor":
            return "PASS"
        if role == "orchestrator":
            if "## Current Run State" in prompt:
                turn["n"] = 2
                step["n"] = 100
                return _tool("run", action="snapshot", reason="before v2")
            if turn["n"] == 2:
                step["n"] += 1
                if step["n"] == 101:
                    return _tool("expert", action="message", name="impl", message="Update to v2")
                if step["n"] == 102:
                    return _tool("audit_stage", stage="implementation")
                return "Updated main.py to v2."
            turn["n"] = 1
            step["n"] += 1
            if step["n"] == 1:
                return _tool("spawn_expert", role="research", name="plan-1", brief="Plan")
            if step["n"] == 2:
                return _tool("write", target="artifact/planning", content="## Plan\nPIVOTAL: ok -> inference(prompt): ok")
            if step["n"] == 3:
                return _tool("audit_stage", stage="planning")
            if step["n"] == 4:
                return _tool("spawn_expert", role="prd_spec", name="prd", brief="PRD & Spec")
            if step["n"] == 5:
                return _tool("write", target="artifact/prd", content="# PRD\n## Requirements\nOK.")
            if step["n"] == 6:
                return _tool("audit_stage", stage="prd")
            if step["n"] == 7:
                return _tool("write", target="artifact/spec", content="# Spec\n## API Interface\nOK.")
            if step["n"] == 8:
                return _tool("audit_stage", stage="spec")
            if step["n"] == 9:
                return _tool("spawn_expert", role="implementation", name="impl", brief="Write main.py")
            if step["n"] == 10:
                return _tool("write", target="artifact/implementation", content="Built.\nSMOKE_CMD: python main.py")
            if step["n"] == 11:
                return _tool("audit_stage", stage="implementation")
            if step["n"] == 12:
                return _tool("spawn_expert", role="qa", name="qa-1", brief="Verify")
            if step["n"] == 13:
                return _tool("write", target="artifact/qa", content="QA verified exit 0.")
            if step["n"] == 14:
                return _tool("audit_stage", stage="qa")
            return "Built main.py v1."
        return "ok"

    settings = Settings(
        runs_dir=tmp_path / "runs",
        memory_db=tmp_path / "memory.db",
        enable_web_search=False,
        enforce_stages=False,
        auto_rerun=False,
    )
    source = StreamingOrchestrator(settings, session_factory=_factory(responder))
    try:
        asyncio.run(_drain(source.send("Build a widget")))
        source_dir = source.ctx.run_dir
        source_artifacts = dict(source.get_artifacts())
        assert (source_dir / "workdir" / "main.py").read_text(encoding="utf-8").strip() == "print('v1')"

        change_orch = StreamingOrchestrator(settings, session_factory=_factory(responder))
        turn["n"], step["n"] = 0, 0
        try:
            asyncio.run(_drain(change_orch.send("Build a widget")))
            asyncio.run(_drain(change_orch.send("Change to v2")))
            assert (change_orch.ctx.workdir / "main.py").read_text(encoding="utf-8").strip() == "print('v2')"
            diff = change_orch.diff_snapshot("v1")
            assert "-print('v1')" in diff and "+print('v2')" in diff
            assert change_orch.rollback("v1")["ok"] is True
            assert (change_orch.ctx.workdir / "main.py").read_text(encoding="utf-8").strip() == "print('v1')"
            assert len(change_orch.list_snapshots()) == 2
        finally:
            asyncio.run(change_orch.aclose())
    finally:
        asyncio.run(source.aclose())

    live_calls = 0

    def no_live_calls(prompt: str, steers: list[str], role: str) -> str:
        nonlocal live_calls
        live_calls += 1
        raise AssertionError("replay must not call live sessions")

    replay = StreamingOrchestrator(settings, session_factory=_factory(no_live_calls))
    try:
        replay_events = asyncio.run(_drain(replay.replay_run(source_dir)))
        assert live_calls == 0
        assert set(replay.get_artifacts()) == set(source_artifacts)
        assert all(e["data"]["ok"] for e in replay_events if e["kind"] == "stage/audit")
        providers = [
            (e.get("data") or {}).get("stats", {}).get("provider")
            for e in replay_events
            if e["kind"] == "agent/end"
        ]
        assert providers and set(providers) == {"replay"}
    finally:
        asyncio.run(replay.aclose())

    fork_roles: list[str] = []
    fork_orch_prompts: list[str] = []
    fork_step = {"n": 0}

    def fork_responder(prompt: str, steers: list[str], role: str):
        fork_roles.append(role)
        if role in {"research", "prd_spec"}:
            raise AssertionError(f"{role} must not re-execute on fork")
        if role == "orchestrator":
            fork_orch_prompts.append(prompt)
            fork_step["n"] += 1
            if fork_step["n"] == 1:
                return _tool("spawn_expert", role="implementation", name="impl", brief="Apply v2 tweak")
            if fork_step["n"] == 2:
                return _tool("write", target="artifact/implementation", content="Built v2.\nSMOKE_CMD: python main.py")
            if fork_step["n"] == 3:
                return _tool("audit_stage", stage="implementation")
            return "Forked implementation complete."
        if role == "implementation":
            if "## Tool Results" in prompt:
                return "Wrote v2."
            return _tool("write", path="main.py", content="print('ok-v2')")
        if role == "auditor":
            return "PASS"
        return "ok"

    fork = StreamingOrchestrator(settings, session_factory=_factory(fork_responder))
    try:
        fork_events = asyncio.run(
            _drain(fork.fork_from(source_dir, from_phase="implementation", message="v2 tweak"))
        )
        assert fork_roles.count("research") == 0
        assert fork_roles.count("prd_spec") == 0
        assert any(e["kind"] == "fork" and e["data"]["source_run"] == source_dir.name for e in fork_events)
        assert any("v2 tweak" in p for p in fork_orch_prompts)
        assert {"planning", "prd", "spec", "implementation"} <= set(fork.get_artifacts())
        assert (fork.ctx.workdir / "main.py").read_text(encoding="utf-8").strip() == "print('ok-v2')"
        assert (source_dir / "workdir" / "main.py").read_text(encoding="utf-8").strip() == "print('v1')"
    finally:
        asyncio.run(fork.aclose())


def test_prd_spec_is_single_agent_locked(tmp_path) -> None:
    assert EXPERTS_BY_NAME["prd_spec"].parallel_allowed is False
    started = asyncio.Event()
    release = asyncio.Event()

    async def responder(prompt: str, steers: list[str], role: str) -> str:
        started.set()
        await release.wait()
        return "# PRD"

    ctx = _ctx(tmp_path, responder, run_id="locked-run")
    team = TeamManager(ctx, SharedBoard(ctx.run_dir, ctx.events), TaskTracker(ctx.events))

    async def scenario() -> None:
        first = asyncio.create_task(team.spawn("prd_spec", "prd-1", "Write PRD"))
        await asyncio.wait_for(started.wait(), timeout=1)
        second = await team.spawn("prd_spec", "prd-2", "Concurrent PRD")
        assert second["ok"] is False and "single-agent" in second["error"]
        release.set()
        res = await first
        assert res["ok"] is True
        await team.aclose_all()

    try:
        asyncio.run(scenario())
    finally:
        _close(ctx)


def test_prd_spec_dispatches_experimentation_spike(tmp_path) -> None:
    def responder(prompt: str, steers: list[str], role: str):
        if role != "prd_spec":
            return "ok"
        if "## Tool Results" in prompt:
            return "# Final PRD\nPIVOTAL: cache helps -> exp:cache-size"
        return _tool(
            "run_spike",
            id="cache-size",
            hypothesis="bigger cache is faster",
            code="print('ok')",
            inputs={"n": 1},
            configs=[{"size": 1}, {"size": 2}],
        )

    ctx = _ctx(tmp_path, responder, run_id="spike-run")
    team = TeamManager(ctx, SharedBoard(ctx.run_dir, ctx.events), TaskTracker(ctx.events))
    try:
        res = asyncio.run(team.spawn("prd_spec", "prd", "Validate cache size"))
        asyncio.run(team.aclose_all())
        assert res["ok"] is True
        assert "exp:cache-size" in ctx.known_sources
        assert "exp:cache-size" in res["output"]
        assert any("cache-size" in item for item in ctx.spike_summaries)
        assert any(e["kind"] == "spike" for e in ctx.events.read())
    finally:
        _close(ctx)


def test_repro_key_only_when_inputs_and_varying_configs() -> None:
    assert repro_key(None, {}, total_configs=2) is None
    assert repro_key({}, {}, total_configs=2) is None
    assert repro_key({"x": 1}, {}, total_configs=1) is None
    key = repro_key({"x": 1}, {"size": 1}, total_configs=2)
    assert key is not None and len(key) == 16
    assert key == repro_key({"x": 1}, {"size": 1}, total_configs=2)
    assert key != repro_key({"x": 1}, {"size": 2}, total_configs=2)


def test_spike_second_run_is_cached_from_memory(tmp_path) -> None:
    run_dir = tmp_path / "run"
    events = EventLog("cache-run", run_dir)
    memory = MemoryStore(tmp_path / "memory.db")
    runner = ExperimentRunner(run_dir, events, memory)
    spec = SpikeSpec("cache", "reuse", "print('ok')", {"x": 1}, [{"a": 1}, {"a": 2}])
    try:
        first = asyncio.run(runner.run_spike(spec))
        assert [o.cached for o in first] == [False, False]
        second = asyncio.run(runner.run_spike(spec))
        assert [o.cached for o in second] == [True, True]
        assert all(o.repro_key for o in second)
    finally:
        events.close()
        memory.close()


def test_hook_registry_orders_isolates_and_fires_live_execution_hooks(tmp_path) -> None:
    registry = HookRegistry()
    order: list[str] = []

    async def first(ctx):
        order.append("first")

    def boom(ctx):
        order.append("boom")
        raise ValueError("boom")

    def last(ctx):
        order.append("last")

    registry.register("before_agent", last, name="last", priority=30)
    registry.register("before_agent", boom, name="boom", priority=20)
    registry.register("before_agent", first, name="first", priority=10)
    ctx: dict = {}
    records = asyncio.run(registry.run("before_agent", ctx))
    assert order == ["first", "boom", "last"]
    assert [r["hook"] for r in records] == ["first", "boom", "last"]
    assert [r["ok"] for r in records] == [True, False, True]
    assert ctx["hook_errors"][0]["hook"] == "boom"

    closed = HookRegistry()

    def hard_fail(ctx):
        raise RuntimeError("closed")

    closed.register("before_tool", hard_fail, name="hard", fail_closed=True)
    with pytest.raises(RuntimeError, match="closed"):
        asyncio.run(closed.run("before_tool", {}))

    fired: set[str] = set()
    live_hooks = HookRegistry()
    for point in HOOK_POINTS:
        live_hooks.register(point, lambda c, p=point: fired.add(p), name=f"rec-{point}")

    step = {"n": 0}

    def responder(prompt: str, steers: list[str], role: str):
        if role == "research":
            if "## Tool Results" not in prompt:
                return _tool("board", action="write", stage="planning", section="notes", content="ok")
            return "Plan ready."
        if role == "auditor":
            return "PASS"
        step["n"] += 1
        if step["n"] == 1:
            return _tool("spawn_expert", role="research", name="scout", brief="Plan")
        if step["n"] == 2:
            return _tool("write", target="artifact/planning", content="## Plan")
        if step["n"] == 3:
            return _tools(
                ("audit_stage", {"stage": "planning"}),
                ("run", {"action": "rollback", "version": "v999"}),
            )
        return "Done."

    settings = Settings(
        runs_dir=tmp_path / "runs",
        memory_db=tmp_path / "memory.db",
        enable_web_search=False,
    )
    orch = StreamingOrchestrator(settings, session_factory=_factory(responder), hooks=live_hooks)
    try:
        asyncio.run(_drain(orch.send("Build hook test")))
    finally:
        asyncio.run(orch.aclose())
    assert fired == set(HOOK_POINTS)


def test_steering_live_delivery_vs_queued_boundary(tmp_path) -> None:
    events = EventLog("steer-run", tmp_path / "run")
    hub = SteeringHub(events)
    session = FakeSession(role="implementation")
    hub.register("implementation", session)

    async def scenario():
        live = await hub.steer("implementation", "focus")
        queued = await hub.steer("qa", "later")
        active = await hub.steer("active", "last")
        return live, queued, active

    try:
        live, queued, active = asyncio.run(scenario())
        assert live == {"ok": True, "target": "implementation", "delivered": "live"}
        assert queued == {"ok": True, "target": "qa", "delivered": "queued"}
        assert active["delivered"] == "live" and active["target"] == "implementation"
        assert session.steers == ["focus", "last"]
        assert hub.drain("qa") == ["later"]
        assert hub.drain("qa") == []
    finally:
        events.close()


def test_native_tool_schemas_and_pi_bridge_http_callback() -> None:
    import httpx

    assert [t["name"] for t in ORCHESTRATOR_TOOLS] == [
        "spawn_expert",
        "expert",
        "tasks",
        "read",
        "write",
        "audit_stage",
        "run",
    ]
    assert {t["name"] for t in expert_tools("research")} == {"tasks", "board", "web"}
    assert {t["name"] for t in expert_tools("prd_spec")} == {"tasks", "board", "web", "run_spike"}
    assert {t["name"] for t in expert_tools("implementation")} == {"tasks", "board"}
    assert {t["name"] for t in expert_tools("qa")} == {"tasks", "board"}
    assert expert_exclude_tools("implementation") == ("bash", "powershell")
    assert expert_exclude_tools("qa") == ("edit", "write")
    assert expert_exclude_tools("research") == ("edit", "write", "bash", "powershell")
    assert expert_extra_builtins("research") == ("ls", "find", "grep")
    assert expert_extra_builtins("prd_spec") == ("ls", "find", "grep")
    assert expert_extra_builtins("experiment") == ("ls", "find", "grep")
    assert expert_extra_builtins("implementation") == ("ls", "find", "grep")
    assert expert_extra_builtins("qa") == ("ls", "find", "grep")

    plan_sess = PiRPCSession(
        Settings(context_window=65536, max_tokens=8192),
        role="research",
        tools=expert_tools("research"),
        tool_handler=lambda n, a: None,
        exclude_tools=expert_exclude_tools("research"),
        extra_builtins=expert_extra_builtins("research"),
    )
    plan_args, _ = plan_sess._build_env_and_args()
    assert "--no-mcp" in plan_args
    assert "--tools" in plan_args and "+ls,+find,+grep" in plan_args
    assert "--exclude-tools" in plan_args and "edit,write,bash,powershell" in plan_args
    assert "--no-builtin-tools" not in plan_args
    asyncio.run(plan_sess.aclose())

    impl_sess = PiRPCSession(
        Settings(),
        role="implementation",
        tools=expert_tools("implementation"),
        tool_handler=lambda n, a: None,
        exclude_tools=expert_exclude_tools("implementation"),
        owned_files=("a.py",),
    )
    impl_args, impl_env = impl_sess._build_env_and_args()
    assert "--no-mcp" in impl_args
    assert "--exclude-tools" in impl_args and "bash,powershell" in impl_args
    assert "--no-builtin-tools" not in impl_args
    assert json.loads(impl_env["HARNESS_OWNED_FILES"]) == ["a.py"]
    asyncio.run(impl_sess.aclose())

    seen: list[tuple[str, dict]] = []

    async def handler(name: str, args: dict):
        seen.append((name, args))
        return {"ok": True, "echo": args.get("x")}

    async def scenario() -> None:
        sess = PiRPCSession(
            Settings(),
            role="orchestrator",
            tools=ORCHESTRATOR_TOOLS,
            tool_handler=handler,
        )
        try:
            await sess._start_bridge_server()
            async with httpx.AsyncClient() as client:
                unauth = await client.post(sess._bridge_url, json={"tool": "read", "args": {}})
                assert unauth.status_code == 401
                ok = await client.post(
                    sess._bridge_url,
                    headers={"Authorization": f"Bearer {sess._bridge_token}"},
                    json={"tool": "read", "args": {"x": "native"}},
                )
                assert ok.status_code == 200
                assert ok.json() == {"result": {"ok": True, "echo": "native"}, "isError": False}
        finally:
            await sess.aclose()

    asyncio.run(scenario())
    assert seen == [("read", {"x": "native"})]


def test_unified_pi_runtime_handles_all_providers_endpoints_and_efforts(monkeypatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key")
    ns = _parser().parse_args([
        "tui",
        "--provider", "openrouter",
        "--base-url", "https://openrouter.ai/api/v1",
        "--api-key-env", "OPENROUTER_API_KEY",
        "--model", "anthropic/claude-sonnet-4",
        "--effort", "high",
        "--tier-model", "fast=local::Qwen3.6-35B-A3B",
        "--tier-effort", "balanced=medium",
    ])
    cfg = _settings(ns)

    deep_spec = resolve_model_spec(cfg, role="orchestrator")
    assert deep_spec.provider == "openrouter"
    assert deep_spec.model == "anthropic/claude-sonnet-4"
    assert deep_spec.effort == "high"
    assert deep_spec.base_url == "https://openrouter.ai/api/v1"
    assert deep_spec.api_key == "sk-or-test-key"
    assert deep_spec.pi_target == "openrouter/anthropic/claude-sonnet-4:high"
    assert deep_spec.needs_custom_provider is True

    bal_spec = resolve_model_spec(cfg, role="implementation")
    assert bal_spec.provider == "openrouter"
    assert bal_spec.effort == "medium"

    fast_spec = resolve_model_spec(cfg, role="research")
    assert fast_spec.provider == "local"
    assert fast_spec.model == "Qwen3.6-35B-A3B"
    assert fast_spec.base_url == cfg.local_url
    assert fast_spec.needs_custom_provider is True

    ollama_spec = resolve_model_spec(Settings(provider="ollama", ollama_model="qwen3:8b"), role="qa")
    assert ollama_spec.base_url == "http://127.0.0.1:11434/v1"
    assert ollama_spec.pi_target == "ollama/qwen3:8b"
    assert ollama_spec.needs_custom_provider is True

    sess = make_session(cfg, role="orchestrator", tools=ORCHESTRATOR_TOOLS, tool_handler=lambda n, a: None)
    assert isinstance(sess, PiRPCSession)
    args, env = sess._build_env_and_args()
    assert "--no-builtin-tools" in args
    assert "-e" in args and any(a.endswith("pi_bridge.ts") for a in args)
    assert "--model" in args and "openrouter/anthropic/claude-sonnet-4:high" in args
    assert "sk-or-test-key" not in " ".join(args)
    assert env["HARNESS_PROVIDER_KEY"] == "sk-or-test-key"
    prov = json.loads(env["HARNESS_PROVIDER_JSON"])
    assert prov["name"] == "openrouter"
    assert prov["baseUrl"] == "https://openrouter.ai/api/v1"
    assert prov["apiKeyEnv"] == "HARNESS_PROVIDER_KEY"
    assert prov["authHeader"] is True
    assert prov["reasoning"] is True
    assert prov["contextWindow"] == cfg.context_window
    assert prov["maxTokens"] == cfg.max_tokens
    assert len(json.loads(env["HARNESS_TOOLS_JSON"])) == 7
    asyncio.run(sess.aclose())

    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.example.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-std-key")
    monkeypatch.setenv("HARNESS_PROVIDER", "openai")
    monkeypatch.setenv("HARNESS_OPENAI_MODEL", "o3-mini")
    monkeypatch.setenv("HARNESS_THINKING_EFFORT", "xhigh")
    env_cfg = Settings.from_env()
    env_spec = resolve_model_spec(env_cfg, role="auditor")
    assert env_spec.provider == "openai"
    assert env_spec.base_url == "https://api.example.test/v1"
    assert env_spec.api_key == "sk-std-key"
    assert env_spec.model == "o3-mini"
    assert env_spec.effort == "xhigh"
    aud_sess = make_session(env_cfg, role="auditor")
    assert isinstance(aud_sess, PiRPCSession)
    asyncio.run(aud_sess.aclose())

    cc_eff = resolve_model_spec(Settings(provider="command-code", thinking_effort="low"), role="auditor")
    assert cc_eff.pi_target == "command-code/deepseek/deepseek-v4.1-flash:low"
    assert cc_eff.needs_custom_provider is False


def test_warmup_turn_updates_verbatim_prompt_and_clean_system_prompt(tmp_path) -> None:
    seen_sys: list[str] = []
    seen_prompts: list[str] = []

    def make(settings, *, role="", system_prompt="", tools=None, tool_handler=None, **kwargs):
        seen_sys.append(system_prompt)
        return FakeSession(
            lambda p, s, r: (seen_prompts.append(p), "Ready.")[1],
            role=role,
            tools=tools,
            tool_handler=tool_handler,
        )

    cfg = Settings(
        provider="openai",
        runs_dir=tmp_path / "runs",
        memory_db=tmp_path / "memory.db",
        enable_web_search=False,
    )
    orch = StreamingOrchestrator(cfg, session_factory=make)
    try:
        asyncio.run(_drain(orch.send("test")))
        assert seen_prompts == ["test"]
        assert "mode" not in seen_sys[0].lower()
        assert "```tool" not in seen_sys[0].lower()
        asyncio.run(_drain(orch.send("Build a tiny CLI")))
        assert orch.ctx is not None and orch.ctx.envelope.user_prompt == "Build a tiny CLI"
    finally:
        asyncio.run(orch.aclose())


def test_cli_serve_passes_full_settings_to_gateway(monkeypatch) -> None:
    import sys
    import types
    import harness.cli as cli_mod
    import harness.gateway.app as gw_mod

    seen: dict = {}

    def fake_create_app(settings):
        seen["settings"] = settings
        return "fake-app"

    def fake_run(app, *, host, port):
        seen["app"], seen["host"], seen["port"] = app, host, port

    monkeypatch.setattr(gw_mod, "create_app", fake_create_app)
    monkeypatch.setitem(sys.modules, "uvicorn", types.SimpleNamespace(run=fake_run))

    cli_mod.main([
        "serve",
        "--host", "0.0.0.0",
        "--port", "8095",
        "--provider", "ollama",
        "--base-url", "http://127.0.0.1:11435",
        "--model", "qwen3:14b",
        "--effort", "high",
        "--auto-rerun",
    ])
    assert seen["app"] == "fake-app"
    assert (seen["host"], seen["port"]) == ("0.0.0.0", 8095)
    assert seen["settings"].provider == "ollama"
    assert seen["settings"].ollama_url == "http://127.0.0.1:11435"
    assert seen["settings"].ollama_model == "qwen3:14b"
    assert seen["settings"].thinking_effort == "high"
    assert seen["settings"].auto_rerun is True


def test_tool_results_include_step_round_and_elapsed_time_budget(tmp_path) -> None:
    seen_orch: list[str] = []
    seen_expert: list[str] = []
    step = {"n": 0}

    def responder(prompt: str, steers: list[str], role: str):
        if role == "research":
            seen_expert.append(prompt)
            if "## Tool Results" not in prompt:
                return _tool("board", action="write", stage="planning", section="s", content="ok")
            return "Expert done."
        seen_orch.append(prompt)
        step["n"] += 1
        if step["n"] == 1:
            return _tool("spawn_expert", role="research", name="scout", brief="Check")
        return "All done."

    settings = Settings(
        runs_dir=tmp_path / "runs",
        memory_db=tmp_path / "memory.db",
        enable_web_search=False,
        max_steps=12,
        max_expert_tool_calls=8,
    )
    orch = StreamingOrchestrator(settings, session_factory=_factory(responder))
    try:
        asyncio.run(_drain(orch.send("Check budget")))
    finally:
        asyncio.run(orch.aclose())
    assert "[step 1/12," in seen_orch[1]
    assert "[tool call 1/8," in seen_expert[1]


def test_rerun_events_max_reruns_cap_and_replay_with_pi_builtins(tmp_path) -> None:
    step = {"n": 0}
    audit_n = {"n": 0}
    saw_exhausted = {"ok": False}

    def responder(prompt: str, steers: list[str], role: str):
        if role == "implementation":
            if "## Tool Results" in prompt:
                return "Updated main.py."
            return _tool("write", path="main.py", content="print('ok')")
        if role == "auditor":
            audit_n["n"] += 1
            return f"BLOCK | semantic gap #{audit_n['n']} | FIX: fix gap #{audit_n['n']}"
        if role == "orchestrator":
            step["n"] += 1
            if step["n"] == 1:
                return _tool("spawn_expert", role="implementation", name="impl", brief="Write main.py")
            if step["n"] == 2:
                return _tool("write", target="artifact/implementation", content="Built.\nSMOKE_CMD: python main.py")
            if step["n"] == 3:
                return _tool("audit_stage", stage="implementation")
            if step["n"] == 4:
                assert '"requires_user_approval": false' in prompt
                assert '"exhausted": false' in prompt
                return _tool("expert", action="message", name="impl", message="Fix gap #1")
            if step["n"] == 5:
                return _tool("audit_stage", stage="implementation")
            if '"exhausted": true' in prompt and '"requires_user_approval": true' in prompt:
                saw_exhausted["ok"] = True
            return "Hit max_reruns cap; awaiting approval."
        return "ok"

    settings = Settings(
        runs_dir=tmp_path / "runs",
        memory_db=tmp_path / "memory.db",
        enable_web_search=False,
        auto_rerun=True,
        max_reruns=1,
    )
    orch = StreamingOrchestrator(settings, session_factory=_factory(responder))
    try:
        events = asyncio.run(_drain(orch.send("Build a CLI")))
        reruns = [e for e in events if e["kind"] == "rerun"]
        assert len(reruns) == 1
        assert reruns[0]["data"]["from"] == "implementation"
        assert orch.get_metrics()["counts"]["reruns"] == 1
        assert saw_exhausted["ok"] is True
        assert orch.pending_rerun is not None and orch.pending_rerun["exhausted"] is True
        run_dir = orch.ctx.run_dir
    finally:
        asyncio.run(orch.aclose())

    from harness.runtime.factory import ReplaySession

    seen_calls: list[str] = []

    async def handler(name: str, args: dict):
        seen_calls.append(name)
        return {"ok": True}

    replay_sess = ReplaySession(
        lambda: (
            "Inspected repo.",
            {"provider": "pi"},
            [
                {"name": "ls", "args": {"path": "."}},
                {"name": "read", "args": {"path": "main.py"}},
                {"name": "board", "args": {"action": "write", "stage": "planning", "section": "s", "content": "x"}},
            ],
        ),
        role="research",
        tool_handler=handler,
    )
    deltas = asyncio.run(_drain(replay_sess.stream_send("go")))
    assert seen_calls == ["board"]
    assert all((d.args or {}).get("_handled") for d in deltas if d.kind in {"tool_start", "tool_end"})
    assert run_dir.is_dir()

    board = SharedBoard(tmp_path / "board_norm", EventLog("bn", tmp_path / "board_norm"))
    board.write("implementation", "brief", "binding spec")
    assert "binding spec" in board.read("implementation/brief")
    assert "binding spec" in board.read("implementation", "implementation/brief.md")
    assert "binding spec" in board.read("board/implementation/brief.md")


def test_send_while_busy_routes_as_live_steer(tmp_path) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    sessions: list[FakeSession] = []

    async def slow_responder(prompt: str, steers: list[str], role: str) -> str:
        started.set()
        await release.wait()
        return f"Done with steers={steers}"

    def factory(settings, *, role="", tools=None, tool_handler=None, **_kwargs):
        sess = FakeSession(slow_responder, role=role, tools=tools, tool_handler=tool_handler)
        sessions.append(sess)
        return sess

    settings = Settings(
        runs_dir=tmp_path / "runs",
        memory_db=tmp_path / "memory.db",
        enable_web_search=False,
    )
    orch = StreamingOrchestrator(settings, session_factory=factory)

    async def scenario() -> None:
        first = asyncio.create_task(_drain(orch.send("Build a simulator")))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        steered_events = await _drain(orch.send("Add wind controls too"))
        assert len(steered_events) == 1
        assert steered_events[0]["kind"] == "steer"
        assert steered_events[0]["data"]["delivered"] == "live"
        assert sessions[0].steers == ["Add wind controls too"]
        release.set()
        first_events = await first
        turn_starts = [e for e in first_events if e["kind"] == "turn/start"]
        assert len(turn_starts) == 1
        await orch.aclose()

    asyncio.run(scenario())


def test_board_write_normalizes_stage_prefix_and_expert_grace_write(tmp_path) -> None:
    from dataclasses import replace

    from harness.orchestrator.team import ExpertThread

    events = EventLog("board-norm", tmp_path)
    board = SharedBoard(tmp_path, events)
    try:
        path = board.write("planning", "planning/env.md", "runtime facts", agent="scout-env")
        assert path == tmp_path / "board" / "planning" / "env.md"
        assert board.read("planning", "env").strip() == "runtime facts"
        assert board.read("board/planning/env").strip() == "runtime facts"
    finally:
        events.close()

    ctx = _ctx(tmp_path / "grace", lambda *_: "ok", run_id="grace-run")
    ctx.settings = replace(ctx.settings, max_expert_tool_calls=2)
    team = TeamManager(ctx, SharedBoard(ctx.run_dir, ctx.events), TaskTracker(ctx.events))
    th = ExpertThread(name="scout-1", role="research", state="running")
    handler = team._make_handler(th)

    async def scenario() -> None:
        r1 = await handler("board", {"action": "read"})
        r2 = await handler("board", {"action": "read"})
        r3 = await handler("board", {"action": "write", "stage": "planning", "section": "design", "content": "done"})
        r4 = await handler("board", {"action": "read"})
        assert "wrap up and write your board note soon" in r1
        assert "wrap up and write your board note soon" in r2
        assert "design.md" in r3
        assert "tool budget reached" in r4

    try:
        asyncio.run(scenario())
        custom = team.tasks.create("Plan", stage="planning", task_id="t-plan")
        assert custom["id"] == "t-plan"
    finally:
        ctx.events.close()


def test_qa_impl_cycle_limit_counts_parallel_fixes_once_and_can_disable(tmp_path) -> None:
    orch = StreamingOrchestrator(
        Settings(
            runs_dir=tmp_path / "runs",
            memory_db=tmp_path / "memory.db",
            enable_web_search=False,
            max_qa_impl_cycles=1,
        ),
        session_factory=_factory(lambda *_: "ok"),
    )
    orch._new_run("Build sand sim")
    try:
        assert orch._check_qa_impl_cycle("implementation", None) is None
        assert orch._qa_impl_cycles == 0
        assert orch._check_qa_impl_cycle("qa", None) is None
        assert orch._check_qa_impl_cycle("implementation", None) is None
        assert orch._check_qa_impl_cycle("implementation", None) is None
        assert orch._qa_impl_cycles == 1
        assert orch._check_qa_impl_cycle("qa", None) is None
        blocked = orch._check_qa_impl_cycle("implementation", None)
        assert blocked is not None
        assert blocked["ok"] is False
        assert blocked["requires_user_approval"] is True
        assert orch.pending_rerun and orch.pending_rerun["qa_impl_limit"] is True

        orch._qa_impl_extra += 1
        assert orch._check_qa_impl_cycle("implementation", None) is None
        assert orch._qa_impl_cycles == 2

        orch.settings = Settings(
            runs_dir=tmp_path / "runs",
            memory_db=tmp_path / "memory.db",
            enable_web_search=False,
            max_qa_impl_cycles=0,
        )
        assert orch._check_qa_impl_cycle("qa", None) is None
        assert orch._check_qa_impl_cycle("implementation", None) is None
    finally:
        asyncio.run(orch.aclose())


def test_stage_gate_pending_rerun_block_and_edit_array_replay(tmp_path) -> None:
    from harness.orchestrator.team import ExpertThread

    orch = StreamingOrchestrator(
        Settings(
            runs_dir=tmp_path / "runs",
            memory_db=tmp_path / "memory.db",
            enable_web_search=False,
        ),
        session_factory=_factory(lambda *_: "ok"),
    )
    orch._new_run("Build app")
    try:
        blocked_stage = asyncio.run(
            orch._exec_tool(
                "spawn_expert",
                {"role": "implementation", "name": "impl", "brief": "Code"},
                turn_id=None,
                auto_rerun=False,
            )
        )
        assert blocked_stage["ok"] is False
        assert "spec" in blocked_stage["error"]

        orch.pending_rerun = {"from": "planning", "violations": ["x"]}
        blocked_pending = asyncio.run(
            orch._exec_tool(
                "spawn_expert",
                {"role": "research", "name": "scout", "brief": "More"},
                turn_id=None,
                auto_rerun=False,
            )
        )
        assert blocked_pending["ok"] is False
        assert blocked_pending["requires_user_approval"] is True

        (orch.ctx.workdir / "a.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
        th = ExpertThread(name="impl", role="implementation", state="running")
        res = asyncio.run(
            orch.team._run_expert_tool(
                th,
                "edit",
                {"path": "a.py", "edits": [{"oldText": "x = 1", "newText": "x = 10"}]},
                None,
            )
        )
        assert res["ok"] is True
        assert (orch.ctx.workdir / "a.py").read_text(encoding="utf-8") == "x = 10\ny = 2\n"
    finally:
        asyncio.run(orch.aclose())

"""Deterministic audit rules, independent auditor sweep, and friction audit."""

from __future__ import annotations

import asyncio

from harness.audit.auditor import Auditor
from harness.audit.friction import run_friction_audit
from harness.audit.rules import (
    STAGES,
    check_runnable_mvp,
    check_source_attribution,
    check_stage_deterministic,
    check_verbatim_fidelity,
    validate_response,
)
from harness.config import Settings, resolve_model
from harness.memory.store import MemoryStore
from harness.observability.events import EventLog
from harness.observability.wire import WireDump
from harness.runtime.factory import FakeSession


def test_check_verbatim_fidelity_exact_extract_and_missing() -> None:
    prompt = "Build a widget with a cache"
    assert check_verbatim_fidelity(prompt, {"planning": f"## {prompt}", "qa": prompt}) == []

    extracts = {"planning": "Build a widget"}
    assert check_verbatim_fidelity(prompt, {"planning": "Build a widget now"}, extracts) == []

    violations = check_verbatim_fidelity(prompt, {"planning": "x"}, {"planning": "not there"})
    assert any("not a substring" in item for item in violations)

    assert any("missing" in item for item in check_verbatim_fidelity(prompt, {"qa": ""}))
    assert any(
        "does not contain" in item
        for item in check_verbatim_fidelity(prompt, {"prd_spec": "unrelated"})
    )


def test_check_source_attribution_resolves_every_source_shape(tmp_path) -> None:
    (tmp_path / "notes.md").write_text("evidence", encoding="utf-8")
    plan = "\n".join(
        (
            "PIVOTAL: url claim -> https://example.com/source",
            "PIVOTAL: local claim -> notes.md",
            "PIVOTAL: experiment claim -> exp:e1",
            "PIVOTAL: memory claim -> mem:42",
            "PIVOTAL: deduction -> inference(notes.md): observed pattern",
        )
    )
    assert check_source_attribution(plan, "", known_sources={"exp:e1"}, roots=[tmp_path]) == []

    assert any(
        "no -> source" in item
        for item in check_source_attribution("PIVOTAL: bare claim", "")
    )
    assert any(
        "unresolved" in item
        for item in check_source_attribution(
            "PIVOTAL: claim -> exp:missing", "", known_sources={"exp:e1"}
        )
    )


def test_check_runnable_mvp_valid_syntax_error_and_failing_smoke(tmp_path) -> None:
    good = tmp_path / "good"
    good.mkdir()
    (good / "main.py").write_text("print('ok')\n", encoding="utf-8")
    assert check_runnable_mvp(good, "SMOKE_CMD: python main.py") == []

    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "main.py").write_text("def broken(:\n", encoding="utf-8")
    assert any("syntax error" in item for item in check_runnable_mvp(broken, ""))

    failing = tmp_path / "failing"
    failing.mkdir()
    (failing / "fail.py").write_text("raise SystemExit(3)\n", encoding="utf-8")
    assert any(
        "smoke command exited 3" in item
        for item in check_runnable_mvp(failing, "SMOKE_CMD: python fail.py")
    )


def test_validate_response_empty_grounded_and_refusal() -> None:
    assert any("empty" in item for item in validate_response("What is it?", ""))
    assert validate_response(
        "What is it?", "See app.py", mode="question", available_artifacts=["app.py"]
    ) == []
    assert any(
        "cites no artifact" in item
        for item in validate_response(
            "What is it?", "It just works.", mode="question", available_artifacts=["app.py"]
        )
    )
    assert any(
        "refusal" in item
        for item in validate_response(
            "Build it", "I cannot do that.", available_artifacts=["app.py"]
        )
    )


def test_auditor_passes_evidence_warn_block_llm_toggle_and_wire(tmp_path) -> None:
    run_dir = tmp_path / "run"
    workdir = run_dir / "workdir"
    workdir.mkdir(parents=True)
    (workdir / "main.py").write_text("print('ok')\n", encoding="utf-8")
    events = EventLog("run-audit-llm", run_dir)
    wire = WireDump(run_dir / "wire")

    state = {"reply": "PASS"}
    sessions: list[FakeSession] = []

    def responder(prompt: str, steers: list[str], role: str) -> str:
        return state["reply"]

    def factory(settings, *, role="", **kwargs):
        session = FakeSession(responder, role=role)
        sessions.append(session)
        return session

    user = "Build a widget"
    artifacts = {
        "planning": f"{user}\nPIVOTAL: claim -> https://example.com/source",
        "implementation": f"{user}\nSMOKE_CMD: python main.py",
    }
    kwargs = dict(
        user_prompt=user,
        artifacts=artifacts,
        workdir=workdir,
        known_sources=set(),
        evidence_block="EXCERPT: alpha",
        spike_summaries=["exp:s1 ok"],
    )
    auditor = Auditor(factory, Settings(enable_web_search=False), events, wire)
    try:
        state["reply"] = "WARN | minor style note"
        planning = asyncio.run(auditor.audit_stage("planning", **kwargs))
        assert "EXCERPT: alpha" in sessions[0].prompts[0]
        assert "exp:s1 ok" in sessions[0].prompts[0]
        assert planning.ok is True
        assert planning.warnings == ["llm: minor style note"]
        assert planning.rerun_from is None
        assert (run_dir / "wire" / "index.jsonl").is_file()

        state["reply"] = "BLOCK | missing collision | FIX: check overlaps in main.py"
        impl = asyncio.run(auditor.audit_stage("implementation", **kwargs))
        assert impl.ok is False
        assert impl.rerun_from == "implementation"
        assert "check overlaps in main.py" in impl.fix_prompt
        assert len(sessions) == 2

        calls_before = len(sessions)
        silent = Auditor(factory, Settings(enable_web_search=False, llm_audit=False), events)
        ok_no_llm = asyncio.run(silent.audit_stage("planning", **kwargs))
        assert len(sessions) == calls_before
        assert ok_no_llm.ok is True

        det_fail = asyncio.run(
            silent.audit_stage(
                "planning",
                **{**kwargs, "artifacts": {"planning": f"{user}\nPIVOTAL: bare claim"}},
            )
        )
        assert det_fail.ok is False
        assert det_fail.deterministic_ok is False
        assert det_fail.cascade is False
    finally:
        events.close()


def test_validate_response_checks_real_file_and_spike_existence() -> None:
    available = ["physics.py", "plan.md"]
    known = {"exp:real"}
    workdir_files = ["physics.py"]

    broken = validate_response(
        "What is in the build?",
        "See sim/fake.py and exp:fake",
        mode="question",
        available_artifacts=available,
        known_sources=known,
        workdir_files=workdir_files,
    )
    assert any("cited nonexistent file: sim/fake.py" in item for item in broken)
    assert any("cited unknown spike: exp:fake" in item for item in broken)

    grounded = validate_response(
        "What is in the build?",
        "See physics.py and exp:real",
        mode="question",
        available_artifacts=available,
        known_sources=known,
        workdir_files=workdir_files,
    )
    assert grounded == []


def test_run_friction_audit_registers_friction_and_conclusion(tmp_path) -> None:
    events_list = [
        {"kind": "phase/start", "phase": "planning", "ts": 100.0},
        {"kind": "phase/end", "phase": "planning", "ts": 101.5},
        {"kind": "steer", "agent": "planning", "data": {"message": "focus"}},
        {"kind": "rerun", "phase": "implementation", "data": {"from": "implementation", "attempt": 1}},
        {"kind": "exception", "phase": "qa", "data": {"error_type": "Boom", "message": "bad"}},
        {"kind": "spike", "data": {"spike_id": "s1", "exit_code": 0}},
        {"kind": "audit/verdict", "phase": "qa", "data": {"ok": False, "violations": ["gap"]}},
    ]
    memory = MemoryStore(tmp_path / "memory.db")
    seen_models: list[str | None] = []

    def capture_factory(settings, *, role="", model=None, **_kwargs):
        seen_models.append(model)
        return FakeSession(lambda *_: "- friction: steer\n- worked: planning\n- worked: spikes", role=role)

    try:
        local_cfg = Settings(provider="local", local_model="Qwen3.6-35B-A3B")
        result = asyncio.run(
            run_friction_audit(
                "run-1",
                events_list,
                memory=memory,
                session_factory=capture_factory,
                settings=local_cfg,
            )
        )
        assert seen_models == ["Qwen3.6-35B-A3B"]
        assert result["slowest_phase"] == "planning"
        assert any("steer" in item for item in result["friction"])
        assert any("planning" in item for item in result["worked"])
        kinds = {row["kind"] for row in memory.recent()}
        assert kinds == {"friction", "conclusion"}
    finally:
        memory.close()


def test_check_stage_deterministic_all_stages(tmp_path) -> None:
    assert STAGES == ("planning", "prd", "spec", "implementation", "qa")
    workdir = tmp_path / "work"
    workdir.mkdir()
    (workdir / "main.py").write_text("print('ok')\n", encoding="utf-8")
    prompt = "Build a cache tool"

    def check(
        stage: str, artifacts: dict[str, str], *, evidence_block: str = ""
    ) -> tuple[list[str], list[str]]:
        return check_stage_deterministic(
            stage,
            user_prompt=prompt,
            artifacts=artifacts,
            workdir=workdir,
            evidence_block=evidence_block,
        )

    passing = {
        "planning": f"{prompt}\nPIVOTAL: local -> https://example.com",
        "prd": f"{prompt}\n## Requirements\nCache lookups.",
        "spec": f"{prompt}\n## API Interface\nFunction get(k).",
        "implementation": f"{prompt}\nSMOKE_CMD: python main.py",
        "qa": f"{prompt}\nVerified exit 0.",
    }
    for stage, body in passing.items():
        violations, _ = check(stage, {stage: body})
        assert violations == [], (stage, violations)

    violations, _ = check("planning", {"planning": f"{prompt}\nPIVOTAL: unsupported"})
    assert any("no -> source" in item for item in violations)

    violations, _ = check("prd", {"prd": f"{prompt}\nhello world"})
    assert any("requirements/goals" in item for item in violations)

    violations, _ = check("spec", {"spec": f"{prompt}\njust prose"})
    assert any("technical spec" in item for item in violations)

    (workdir / "bad.py").write_text("def broken(:\n", encoding="utf-8")
    violations, _ = check(
        "implementation", {"implementation": f"{prompt}\nSMOKE_CMD: python main.py"}
    )
    assert any("syntax error" in item for item in violations)
    (workdir / "bad.py").unlink()

    violations, _ = check("qa", {"qa": f"{prompt}\nnothing checked"})
    assert any("observed execution" in item for item in violations)

    violations, _ = check("deploy", {"deploy": prompt})
    assert any("unknown stage" in item for item in violations)

    _, warnings = check(
        "planning", {"planning": passing["planning"]}, evidence_block="UNVERIFIED: empty"
    )
    assert warnings


def test_auditor_audit_stage_deterministic_short_circuits_and_llm_fix_prompt(
    tmp_path,
) -> None:
    settings = Settings(enable_web_search=False)
    run_dir = tmp_path / "run"
    workdir = run_dir / "workdir"
    workdir.mkdir(parents=True)
    events = EventLog("run-stage-audit", run_dir)
    seen_models: list[str] = []
    sessions: list[FakeSession] = []
    state = {"reply": "PASS"}

    def responder(prompt: str, steers: list[str], role: str) -> str:
        return state["reply"]

    def factory(settings, *, role="", model=None, **kwargs):
        seen_models.append(model)
        session = FakeSession(responder, role=role)
        sessions.append(session)
        return session

    auditor = Auditor(factory, settings, events, WireDump(run_dir / "wire"))
    try:
        (workdir / "main.py").write_text("def bad(:\n", encoding="utf-8")
        verdict = asyncio.run(
            auditor.audit_stage(
                "implementation",
                user_prompt="Build app",
                artifacts={"implementation": "Build app"},
                workdir=workdir,
            )
        )
        assert verdict.ok is False
        assert verdict.deterministic_ok is False
        assert verdict.fix_prompt
        assert "syntax error" in verdict.fix_prompt
        assert len(sessions) == 0
        for kind in ("audit/verdict", "stage/audit"):
            matches = [e for e in events.read() if e["kind"] == kind]
            assert matches
            assert matches[-1]["data"]["deterministic_ok"] is False

        (workdir / "main.py").write_text("print('ok')\n", encoding="utf-8")
        state["reply"] = (
            "BLOCK | missing error handling | FIX: raise KeyError on missing key in main.py\n"
            "WARN | minor doc gap"
        )
        verdict = asyncio.run(
            auditor.audit_stage(
                "implementation",
                user_prompt="Build app",
                artifacts={"implementation": "Build app\nSMOKE_CMD: python main.py"},
                workdir=workdir,
            )
        )
        assert len(sessions) == 1
        assert seen_models[-1] == resolve_model(settings, "deep")
        assert verdict.ok is False
        assert verdict.deterministic_ok is True
        assert verdict.violations == ["llm: missing error handling"]
        assert verdict.warnings == ["llm: minor doc gap"]
        assert "raise KeyError on missing key in main.py" in verdict.fix_prompt

        state["reply"] = "PASS"
        verdict = asyncio.run(
            auditor.audit_stage(
                "implementation",
                user_prompt="Build app",
                artifacts={"implementation": "Build app\nSMOKE_CMD: python main.py"},
                workdir=workdir,
            )
        )
        assert verdict.ok is True
        assert verdict.deterministic_ok is True
        assert verdict.violations == []
        assert verdict.fix_prompt == ""
    finally:
        events.close()


def test_auditor_includes_cited_source_excerpts_and_recalled_memory(tmp_path) -> None:
    run_dir = tmp_path / "run"
    workdir = run_dir / "workdir"
    workdir.mkdir(parents=True)
    events = EventLog("run-evidence", run_dir)
    sessions: list[FakeSession] = []

    def factory(settings, *, role="", **_kwargs):
        session = FakeSession(lambda *_: "PASS", role=role)
        sessions.append(session)
        return session

    auditor = Auditor(factory, Settings(enable_web_search=False), events)
    try:
        cited = "https://example.com/sand-physics"
        verdict = asyncio.run(
            auditor.audit_stage(
                "planning",
                user_prompt="Build sand sim",
                artifacts={
                    "planning": f"Build sand sim\nPIVOTAL: bottom-up sweep -> {cited}\nPIVOTAL: cached probe -> mem:7"
                },
                workdir=workdir,
                evidence_block="x" * 30000,
                source_excerpts={cited: f"## Fetched source: Sand <{cited}>\nBOTTOM_UP_SWEEP_PROOF"},
                recalled_memory="- `mem:7` env probe — Node v22 confirmed",
            )
        )
        assert verdict.ok is True
        prompt = sessions[0].prompts[0]
        assert "BOTTOM_UP_SWEEP_PROOF" in prompt
        assert "## Recalled memories" in prompt
        assert "mem:7" in prompt
    finally:
        events.close()


def test_experiment_runner_strips_exp_prefix_and_uses_workdir_cwd(tmp_path, monkeypatch) -> None:
    from pathlib import Path

    from harness.experiments.runner import ExperimentRunner, SpikeSpec

    monkeypatch.chdir(tmp_path)
    run_dir = Path("runs/run-spike-cwd")
    events = EventLog("run-spike-cwd", run_dir)
    runner = ExperimentRunner(run_dir, events)
    try:
        outcomes = asyncio.run(
            runner.run_spike(
                SpikeSpec(
                    id="exp:env-probe",
                    hypothesis="Runs inside workdir with normalized id even when run_dir is relative",
                    code="import os; print(os.getcwd())\n",
                )
            )
        )
        assert len(outcomes) == 1
        assert outcomes[0].spike_id == "env-probe"
        assert outcomes[0].exit_code == 0
        assert Path(outcomes[0].stdout.strip()).resolve() == (tmp_path / run_dir / "workdir").resolve()
    finally:
        events.close()


def test_auditor_fails_closed_on_empty_unparseable_bold_pipe_and_model_error(tmp_path) -> None:
    run_dir = tmp_path / "run"
    workdir = run_dir / "workdir"
    workdir.mkdir(parents=True)
    (workdir / "app.py").write_text("print('hi')\n", encoding="utf-8")
    events = EventLog("run-fail-closed", run_dir)
    replies = ["", "FAIL: missing tests", "**BLOCK** | a | b broken | FIX: fix a and b"]

    def make_factory(text: str | Exception):
        def factory(settings, *, role="", **_kwargs):
            if isinstance(text, Exception):
                raise text
            return FakeSession(lambda *_: text, role=role)
        return factory

    base = dict(
        user_prompt="Build app",
        artifacts={
            "prd": "Build app\n## Requirements\nMust print hi.",
            "spec": "Build app\n## Spec\nModule app.py.",
            "implementation": "Build app\nSMOKE_CMD: python app.py",
        },
        workdir=workdir,
    )
    try:
        for bad in replies:
            auditor = Auditor(make_factory(bad), Settings(enable_web_search=False), events)
            v = asyncio.run(auditor.audit_stage("implementation", **base))
            assert v.ok is False, bad
            assert v.violations
        err_auditor = Auditor(make_factory(RuntimeError("401 Unauthorized")), Settings(enable_web_search=False), events)
        v_err = asyncio.run(err_auditor.audit_stage("implementation", **base))
        assert v_err.ok is False
        assert any("401 Unauthorized" in item for item in v_err.violations)

        seen_prompts: list[str] = []
        def capture(settings, *, role="", **_kwargs):
            sess = FakeSession(lambda *_: "PASS", role=role)
            seen_prompts.append(sess)
            return sess
        ok_auditor = Auditor(capture, Settings(enable_web_search=False), events)
        v_ok = asyncio.run(ok_auditor.audit_stage("implementation", **base))
        assert v_ok.ok is True
        prompt_text = seen_prompts[0].prompts[0]
        assert "print('hi')" in prompt_text
        assert "## PRD reference" in prompt_text
        assert "## Spec reference" in prompt_text
    finally:
        events.close()


def test_qa_deterministic_rejects_failures_and_subprocesses_strip_secrets(tmp_path, monkeypatch) -> None:
    from harness.experiments.runner import ExperimentRunner, SpikeSpec

    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-test-value")
    run_dir = tmp_path / "run"
    workdir = run_dir / "workdir"
    workdir.mkdir(parents=True)
    (workdir / "check_env.py").write_text(
        "import os, sys; sys.exit(1 if os.environ.get('OPENAI_API_KEY') else 0)\n",
        encoding="utf-8",
    )
    v_impl, _ = check_stage_deterministic(
        "implementation",
        user_prompt="Build app",
        artifacts={"implementation": "Build app\nSMOKE_CMD: python check_env.py"},
        workdir=workdir,
    )
    assert v_impl == []

    v_qa_bad, _ = check_stage_deterministic(
        "qa",
        user_prompt="Build app",
        artifacts={"qa": "Build app\n3 tests FAILED, exit code 1"},
        workdir=workdir,
    )
    assert any("failure/non-zero exit" in item for item in v_qa_bad)

    v_qa_ok, _ = check_stage_deterministic(
        "qa",
        user_prompt="Build app",
        artifacts={"qa": "Build app\n120 passed, 0 failed, exit code 0"},
        workdir=workdir,
    )
    assert v_qa_ok == []

    events = EventLog("run-cache-code", run_dir)
    memory = MemoryStore(tmp_path / "mem.db")
    runner = ExperimentRunner(run_dir, events, memory)
    try:
        o1 = asyncio.run(
            runner.run_spike(
                SpikeSpec(
                    id="s-ok",
                    hypothesis="First script",
                    code="import os; print('KEY=' + str(os.environ.get('OPENAI_API_KEY')))\n",
                    inputs={"x": 1},
                    configs=[{"c": 1}, {"c": 2}],
                )
            )
        )
        assert "KEY=None" in o1[0].stdout
        o2 = asyncio.run(
            runner.run_spike(
                SpikeSpec(
                    id="s-fail",
                    hypothesis="Different script with same inputs/configs",
                    code="import sys; sys.exit(1)\n",
                    inputs={"x": 1},
                    configs=[{"c": 1}, {"c": 2}],
                )
            )
        )
        assert o2[0].exit_code == 1 and o2[0].cached is False
    finally:
        events.close()
        memory.close()


def test_pi_rpc_fails_closed_on_assistant_error_and_waits_for_retry() -> None:
    from harness.runtime.pi_rpc import PiRPCSession

    async def scenario() -> None:
        sess = PiRPCSession(Settings(enable_web_search=False), role="auditor")
        loop = asyncio.get_running_loop()
        sess._turn = loop.create_future()
        sess._dispatch({"type": "auto_retry_start"})
        sess._dispatch({"type": "agent_end", "messages": [{"role": "assistant", "stopReason": "error", "errorMessage": "503"}]})
        assert not sess._turn.done()
        sess._dispatch({"type": "auto_retry_end", "success": True})
        sess._dispatch({"type": "agent_end", "messages": [{"role": "assistant", "content": [{"type": "text", "text": "PASS"}]}]})
        assert sess._turn.done() and sess._final_text == "PASS"

        sess._turn = loop.create_future()
        sess._dispatch({"type": "agent_end", "messages": [{"role": "assistant", "stopReason": "error", "errorMessage": "401 Unauthorized"}]})
        assert sess._turn.done()
        try:
            sess._turn.result()
            raise AssertionError("expected RuntimeError")
        except RuntimeError as exc:
            assert "401 Unauthorized" in str(exc)

    asyncio.run(scenario())

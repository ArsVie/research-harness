"""Live end-to-end interaction tests against real Pi RPC (Command Code) and web search.

Run explicitly with:
    $env:HARNESS_LIVE_E2E='1'; .venv\\Scripts\\python.exe -m pytest tests/interactions/test_live_pi_e2e.py -v -s
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from harness.config import Settings
from harness.observability.inspector import RunInspector
from harness.orchestrator.engine import StreamingOrchestrator
from harness.research_tools.web import web_search
from harness.runtime.pi_rpc import PiRPCSession

pytestmark = pytest.mark.skipif(
    os.environ.get("HARNESS_LIVE_E2E") != "1",
    reason="Set HARNESS_LIVE_E2E=1 to run live Pi RPC + web E2E tests",
)


async def _drain(iterator) -> list[dict]:
    return [ev async for ev in iterator]


def test_live_pi_rpc_streaming_and_web_search(tmp_path: Path) -> None:
    async def run() -> None:
        hits = await web_search("symplectic euler integration physics python", max_results=4)
        print(f"\n[LIVE WEB] hits={len(hits)} sample={ascii(hits[:2])}")
        assert len(hits) >= 1 and hits[0]["url"].startswith("https://")

        settings = Settings(
            provider="pi",
            model="command-code/deepseek/deepseek-v4.1-flash:low",
            runs_dir=tmp_path / "runs",
            memory_db=tmp_path / "memory.db",
        )
        session = PiRPCSession(settings, role="probe", no_tools=True, cwd=tmp_path)
        try:
            chunks: list[str] = []
            async for delta in session.stream_send("Reply with the exact token: HARNESS_LIVE_OK"):
                if delta.kind == "text":
                    chunks.append(delta.text)
            text = "".join(chunks)
            stats = await session.stats()
            print(f"[LIVE PI RPC] reply={text.strip()!r} stats_keys={list(stats.keys())}")
            assert "HARNESS_LIVE_OK" in text
            assert session.last_reply is not None
        finally:
            await session.aclose()

    asyncio.run(run())


def test_live_full_pipeline_physics_engine_qa_and_change(tmp_path: Path) -> None:
    async def run() -> None:
        settings = Settings(
            provider="pi",
            model="command-code/deepseek/deepseek-v4.1-flash:medium",
            fast_model="command-code/deepseek/deepseek-v4.1-flash:low",
            auditor_model="command-code/deepseek/deepseek-v4.1-flash:high",
            tier_fast="command-code/deepseek/deepseek-v4.1-flash:low",
            tier_balanced="command-code/deepseek/deepseek-v4.1-flash:low",
            tier_deep="command-code/deepseek/deepseek-v4.1-flash:medium",
            runs_dir=tmp_path / "runs",
            memory_db=tmp_path / "memory.db",
            auto_rerun=True,
            enable_web_search=True,
            enable_friction_audit=True,
        )
        prompt = (
            "Build a minimal, zero-dependency Python 2D particle physics engine in physics.py "
            "with gravity and floor bounce (restitution), plus a runnable test_physics.py using unittest "
            "and declare `SMOKE_CMD: python test_physics.py` in the implementation artifact. "
            "Follow planning -> prd -> spec -> implementation -> qa, tracking tasks, running a "
            "`run_spike` experiment during spec comparing explicit euler vs symplectic euler oscillator "
            "energy drift with reproducible inputs (dt, steps, k) and two configs, and auditing every "
            "stage with `audit_stage`."
        )
        orch = StreamingOrchestrator(settings)
        try:
            events = await _drain(orch.send(prompt))
            kinds = {e["kind"] for e in events}
            print("\n[LIVE PIPELINE] event kinds:", sorted(kinds))
            print("[LIVE PIPELINE] artifacts:", sorted(orch.get_artifacts()))
            print("[LIVE PIPELINE] workdir files:", orch.list_workdir_files())
            print("[LIVE PIPELINE] threads:", orch.get_threads())
            print("[LIVE PIPELINE] tasks:", orch.get_tasks())
            print("[LIVE PIPELINE] metrics:", orch.get_metrics())

            stage_audits = [e for e in events if e["kind"] == "stage/audit"]
            print(
                "[LIVE PIPELINE] stage audits:",
                [(e["data"].get("stage"), e["data"].get("ok")) for e in stage_audits[-6:]],
            )

            assert {"chunk", "artifact", "stage/audit", "thread/state"} <= kinds
            assert len(orch.get_artifacts()) >= 2
            assert any(f.endswith(".py") for f in orch.list_workdir_files())

            test_py = next(
                (f for f in orch.list_workdir_files() if f.startswith("test_") and f.endswith(".py")),
                None,
            )
            assert test_py is not None, orch.list_workdir_files()
            proc = subprocess.run(
                [sys.executable, test_py],
                cwd=orch.ctx.workdir,
                capture_output=True,
                text=True,
                timeout=60,
            )
            print(f"[LIVE SMOKE] {test_py} exit={proc.returncode}\n{(proc.stdout + proc.stderr)[:400]}")
            assert proc.returncode == 0

            qa_events = await _drain(
                orch.send(
                    "Which files implement the 2D physics engine and what did the experiment or QA verify?"
                )
            )
            qa_text = "".join(
                e["data"]["text"]
                for e in qa_events
                if e["kind"] == "chunk" and e.get("agent") == "orchestrator"
            ) or "".join(e["data"]["text"] for e in qa_events if e["kind"] == "chunk")
            print(f"[LIVE Q&A] {qa_text[:400]}")
            assert qa_text.strip()
            assert "DSML" not in qa_text
            assert "```tool" not in qa_text

            change_events = await _drain(
                orch.send(
                    "Add optional linear air drag damping (drag=0.0 default) to the particle step "
                    "function, verify drag reduces speed in test_physics.py, and re-audit implementation."
                )
            )
            assert any(e["kind"] == "stage/audit" for e in change_events) or any(
                e["kind"] == "tool/call" for e in change_events
            )

            inspector = RunInspector(orch.ctx.run_dir)
            summary = inspector.format_summary()
            print(f"\n[LIVE INSPECTOR]\n{summary[:600]}")
            assert orch.run_id in summary
            assert len(orch.memory.recent(limit=10)) >= 1
        finally:
            await orch.aclose()

    asyncio.run(run())

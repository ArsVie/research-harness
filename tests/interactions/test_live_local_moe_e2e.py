"""Live end-to-end test against a locally executed open-source model via llama-server.

Expects an OpenAI-compatible local server (e.g. llama-server serving a local GGUF model)
reachable at HARNESS_LOCAL_URL (default http://127.0.0.1:8080/v1).

Run explicitly with:
    HARNESS_LIVE_LOCAL_E2E=1 uv run pytest tests/interactions/test_live_local_moe_e2e.py -v -s
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from harness.config import Settings
from harness.observability.inspector import RunInspector
from harness.orchestrator.engine import StreamingOrchestrator
from harness.runtime.factory import make_session

pytestmark = pytest.mark.skipif(
    os.environ.get("HARNESS_LIVE_LOCAL_E2E") != "1",
    reason="Set HARNESS_LIVE_LOCAL_E2E=1 with llama-server running to run local MoE E2E tests",
)


async def _drain(iterator) -> list[dict]:
    return [ev async for ev in iterator]


def _local_settings(tmp_path: Path) -> Settings:
    url = os.environ.get("HARNESS_LOCAL_URL", "http://127.0.0.1:8080/v1")
    model = os.environ.get("HARNESS_LOCAL_MODEL", "Qwen3.6-35B-A3B")
    return Settings(
        provider="local",
        local_url=url,
        local_model=model,
        runs_dir=tmp_path / "runs",
        memory_db=tmp_path / "memory.db",
        max_reruns=1,
        auto_rerun=True,
        enable_web_search=True,
        enable_friction_audit=True,
    )


def test_live_local_moe_streaming_session(tmp_path: Path) -> None:
    async def run() -> None:
        settings = _local_settings(tmp_path)
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(f"{settings.local_url.rstrip('/')}/models")
            r.raise_for_status()
            models = [m["id"] for m in r.json().get("data") or []]
            print(f"\n[LOCAL SERVER] url={settings.local_url} models={models}")
            assert models

        session = make_session(settings, role="probe", system_prompt="Be concise.", no_tools=True)
        try:
            chunks: list[str] = []
            thinking = 0
            async for d in session.stream_send("Reply with the exact token: LOCAL_MOE_OK"):
                if d.kind == "text":
                    chunks.append(d.text)
                elif d.kind == "thinking":
                    thinking += 1
            text = "".join(chunks)
            stats = await session.stats()
            print(f"[LOCAL MOE STREAM] text={text.strip()!r} thinking_chunks={thinking} stats={stats}")
            assert "LOCAL_MOE_OK" in text
            assert stats["tokens"]["output"] > 0
        finally:
            await session.aclose()

    asyncio.run(run())


def test_live_local_moe_full_pipeline_mock_db_api_and_qa(tmp_path: Path) -> None:
    async def run() -> None:
        settings = _local_settings(tmp_path)
        prompt = (
            "Build a minimal zero-dependency Python mock database query API in mock_db.py "
            "supporting insert, get(id), query(filter_fn), and KeyError on missing id, "
            "plus a unittest file test_mock_db.py. Include `SMOKE_CMD: python test_mock_db.py` "
            "on its own line in implementation.md. Before locking spec.md, run one spike "
            "benchmarking linear scan vs dict index lookup with reproducible inputs (n=500) and two configs."
        )
        orch = StreamingOrchestrator(settings)
        try:
            events = await _drain(orch.send(prompt, friction_audit=True))
            kinds = {e["kind"] for e in events}
            print("\n[LOCAL MOE PIPELINE] kinds:", sorted(kinds))
            print("[LOCAL MOE PIPELINE] artifacts:", list(orch.get_artifacts()))
            print("[LOCAL MOE PIPELINE] workdir files:", orch.list_workdir_files())
            print("[LOCAL MOE PIPELINE] metrics:", orch.get_metrics())

            verdicts = [e["data"] for e in events if e["kind"] == "stage/audit"]
            print("[LOCAL MOE PIPELINE] stage audits:", [(v.get("stage"), v.get("ok")) for v in verdicts])

            assert {"phase/start", "phase/end", "chunk", "artifact", "stage/audit", "friction/audit"} <= kinds
            assert {"planning", "prd", "spec", "implementation", "qa"} <= set(orch.get_artifacts())
            assert any(f.endswith(".py") for f in orch.list_workdir_files())

            test_py = next((f for f in orch.list_workdir_files() if f.startswith("test_") and f.endswith(".py")), None)
            if test_py:
                proc = subprocess.run(
                    [sys.executable, test_py],
                    cwd=orch.ctx.workdir,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                print(f"[LOCAL MOE SMOKE] {test_py} exit={proc.returncode}\n{(proc.stdout + proc.stderr)[:400]}")
                assert proc.returncode == 0

            qa_events = await _drain(
                orch.send("Which file implements the mock database API and how is a missing id handled?")
            )
            qa_text = "".join(e["data"]["text"] for e in qa_events if e["kind"] == "chunk" and e["agent"] == "orchestrator")
            print(f"[LOCAL MOE Q&A] {qa_text[:400]}")
            assert qa_text.strip()

            inspector = RunInspector(orch.ctx.run_dir)
            print(f"\n[LOCAL MOE INSPECTOR]\n{inspector.format_summary()[:500]}")
            assert orch.get_metrics()["tokens"]["total"] > 0
            assert len(orch.memory.recent(limit=10)) >= 1
        finally:
            await orch.aclose()

    asyncio.run(run())

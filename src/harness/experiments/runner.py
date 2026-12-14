"""Experimentation Expert: run reproducible spike scripts, cache verified outcomes."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harness.memory.store import MemoryStore
from harness.observability.events import EventLog

from .hashing import repro_key

_WIN_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_MAX_OUTPUT = 2000


@dataclass
class SpikeSpec:
    id: str
    hypothesis: str
    code: str
    inputs: dict[str, Any] = field(default_factory=dict)
    configs: list[dict[str, Any]] = field(default_factory=lambda: [{}])
    timeout_s: float = 20.0


@dataclass
class SpikeOutcome:
    spike_id: str
    config: dict[str, Any]
    repro_key: str | None
    exit_code: int
    stdout: str
    stderr: str
    elapsed_ms: float
    cached: bool = False


def _condense(spec: SpikeSpec, outcomes: list[SpikeOutcome]) -> str:
    lines = [f"## exp:{spec.id} — {spec.hypothesis}"]
    for o in outcomes:
        status = "cached" if o.cached else f"exit {o.exit_code}"
        detail = " ".join((o.stdout or o.stderr).split())[:300]
        lines.append(f"- `{json.dumps(o.config, sort_keys=True)}` {status} ({o.elapsed_ms:.0f}ms): {detail}")
    return "\n".join(lines)


class ExperimentRunner:
    def __init__(self, run_dir: Path, events: EventLog, memory: MemoryStore | None = None) -> None:
        self.run_dir = run_dir
        self.events = events
        self.memory = memory

    async def run_spike(self, spec: SpikeSpec) -> list[SpikeOutcome]:
        """Run every config of a spike, reusing cached verified outcomes by key."""
        clean_id = re.sub(r"^(?:exp:)+", "", spec.id.strip(), flags=re.I) or "spike"
        if clean_id != spec.id:
            spec = SpikeSpec(
                id=clean_id,
                hypothesis=spec.hypothesis,
                code=spec.code,
                inputs=spec.inputs,
                configs=spec.configs,
                timeout_s=spec.timeout_s,
            )
        spikes_dir = self.run_dir / "spikes"
        spikes_dir.mkdir(parents=True, exist_ok=True)
        workdir = self.run_dir / "workdir"
        workdir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^\w.-]+", "_", spec.id)
        script = spikes_dir / f"{safe_id}.py"
        script.write_text(spec.code, encoding="utf-8")

        configs = spec.configs or [{}]
        outcomes = [
            await self._one(spec, config, script, workdir, len(configs)) for config in configs
        ]
        summary = _condense(spec, outcomes)
        run_id = getattr(self.events, "run_id", self.run_dir.name)

        for o in outcomes:
            if self.memory and not o.cached:
                self.memory.add(
                    "experiment",
                    run_id,
                    f"exp:{spec.id} {spec.hypothesis}",
                    _condense(spec, [o]),
                    tags="spike,experiment",
                    repro_key=o.repro_key if o.exit_code == 0 else None,
                )

        self.events.append(
            "spike",
            phase="experiment",
            agent="experiment",
            data={
                "spike_id": spec.id,
                "hypothesis": spec.hypothesis,
                "summary": summary,
                "outcomes": [
                    {**o.__dict__, "stdout": o.stdout[:_MAX_OUTPUT], "stderr": o.stderr[:_MAX_OUTPUT]}
                    for o in outcomes
                ],
            },
        )
        return outcomes

    async def _one(
        self, spec: SpikeSpec, config: dict[str, Any], script: Path, workdir: Path, total_configs: int
    ) -> SpikeOutcome:
        key = repro_key(spec.inputs, config, total_configs=total_configs, code=spec.code)
        if key and self.memory:
            hit = self.memory.find_by_repro_key(key)
            if hit:
                return SpikeOutcome(
                    spec.id, config, key, 0, hit.get("body", ""), "", 0.0, cached=True
                )

        secret_re = re.compile(r"(?:_KEY|_TOKEN|_SECRET|_PASSWORD|_CREDENTIAL|API_KEY|AUTH)$", re.I)
        env = {
            **{k: v for k, v in os.environ.items() if not secret_re.search(k)},
            "HARNESS_INPUTS": json.dumps(spec.inputs, sort_keys=True),
            "HARNESS_CONFIG": json.dumps(config, sort_keys=True),
        }
        started = time.perf_counter()
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(script.resolve()),
            cwd=str(workdir.resolve()),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            creationflags=_WIN_FLAGS,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), spec.timeout_s)
        except TimeoutError:
            proc.kill()
            out, err = await proc.communicate()
            err += f"\n[timeout after {spec.timeout_s}s]".encode("utf-8")

        return SpikeOutcome(
            spike_id=spec.id,
            config=config,
            repro_key=key,
            exit_code=proc.returncode,
            stdout=out.decode("utf-8", "replace"),
            stderr=err.decode("utf-8", "replace"),
            elapsed_ms=(time.perf_counter() - started) * 1000,
        )

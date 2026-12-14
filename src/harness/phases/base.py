"""Declarative experts, the verbatim envelope, and artifact helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from ..config import Settings
    from ..hooks.registry import HookRegistry
    from ..memory.store import MemoryStore
    from ..observability.events import EventLog
    from ..observability.wire import WireDump
    from ..orchestrator.steer import SteeringHub
    from ..runtime.factory import SessionFactory


@dataclass(frozen=True)
class RunEnvelope:
    run_id: str
    user_prompt: str
    roots: tuple[Path, ...] = ()
    extracts: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ExpertSpec:
    name: str
    phase: str
    role_summary: str
    parallel_allowed: bool
    read_only: bool
    no_tools: bool
    default_tier: Literal["fast", "balanced", "deep"] = "balanced"


ROSTER: tuple[ExpertSpec, ...] = (
    ExpertSpec("research", "planning", "Research files, web, and papers to gather grounded facts, options, and sources.", True, True, True, "fast"),
    ExpertSpec("prd_spec", "prd_spec", "Turn the plan into a consolidated PRD and spec.", False, True, True, "deep"),
    ExpertSpec("experiment", "experiment", "Run spikes to verify pivotal claims empirically.", True, False, True, "balanced"),
    ExpertSpec("implementation", "implementation", "Write a runnable MVP into the workdir.", True, False, False, "balanced"),
    ExpertSpec("qa", "qa", "Verify real user interactions and answer questions.", False, True, True, "balanced"),
    ExpertSpec("auditor", "auditor", "Independently audit fidelity, evidence, and the MVP.", False, True, True, "deep"),
)
EXPERTS_BY_NAME: dict[str, ExpertSpec] = {spec.name: spec for spec in ROSTER}


@dataclass
class RunContext:
    envelope: RunEnvelope
    settings: Settings
    run_dir: Path
    workdir: Path
    events: EventLog
    wire: WireDump
    hooks: HookRegistry
    memory: MemoryStore
    steerer: SteeringHub
    session_factory: SessionFactory
    artifacts: dict[str, str] = field(default_factory=dict)
    known_sources: set[str] = field(default_factory=set)
    spike_summaries: list[str] = field(default_factory=list)
    evidence_block: str = ""
    source_excerpts: dict[str, str] = field(default_factory=dict)
    phase_event_id: str | None = None


def verbatim_block(envelope: RunEnvelope, phase: str) -> str:
    """The exact user request (or its phase extract), never paraphrased."""
    return f"## Verbatim User Request\n> {envelope.extracts.get(phase, envelope.user_prompt)}"


def save_artifact(ctx: RunContext, phase: str, filename: str, content: str) -> Path:
    """Write an artifact, guaranteeing the verbatim request survives at the top."""
    verbatim = ctx.envelope.extracts.get(phase, ctx.envelope.user_prompt)
    if verbatim not in content:
        content = f"{verbatim_block(ctx.envelope, phase)}\n\n{content}"
    path = ctx.run_dir / "artifacts" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    ctx.artifacts[phase] = content
    ctx.events.append(
        "artifact",
        phase=phase,
        data={"name": filename, "path": str(path), "chars": len(content)},
        parent_id=ctx.phase_event_id,
    )
    return path

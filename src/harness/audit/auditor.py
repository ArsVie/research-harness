"""Independent stage auditor: deterministic rules first, then one read-only LLM sweep."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import resolve_role_model
from .rules import check_stage_deterministic

_FINDING = re.compile(r"^\s*(planning|prd_spec|implementation|qa)\s*:\s*(.+)$", re.I)
_FINDING_TIER = re.compile(
    r"^\s*(planning|prd_spec|implementation|qa)\s*\|\s*(BLOCK|WARN)\s*\|\s*(.+)$", re.I
)
_STAGE_BLOCK = re.compile(r"^\s*BLOCK\s*\|\s*(.+)$", re.I)
_STAGE_WARN = re.compile(r"^\s*WARN\s*\|\s*(.+)$", re.I)
_STAGE_PASS = re.compile(r"^\s*(?:PASS|NONE)(?:\b|\s*$)", re.I)
_FIX_SPLIT = re.compile(r"\s*\|\s*FIX\s*:\s*", re.I)
_STAGE_SYSTEM = """You are an independent stage auditor. Judge the supplied stage artifact strictly on that stage's scope against the verbatim user request, evidence excerpts, spike outputs, and recalled memories.
Reply PASS if it holds; otherwise output one line per finding:
BLOCK | <concrete defect> | FIX: <exact actionable fix instruction for the producer>
WARN | <minor caveat>
Use BLOCK for (a) PIVOTAL claims unsupported by or contradicting their cited source/spike/memory excerpt, or (b) concrete verbatim user requirements missing or broken for this stage."""
_STAGE_SCOPE: dict[str, str] = {
    "planning": "Research findings, options/trade-offs, recommended architecture, open risks/spikes, and cited sources (implementation code and function-level contracts belong to later stages).",
    "prd": "User-facing goals, scope, behaviors, and verifiable acceptance criteria (code and low-level internals belong to spec/implementation).",
    "spec": "Concrete architecture, file/module layout, data structures, interfaces/contracts, and test/smoke plan.",
    "implementation": "Runnable code and tests in workdir satisfying the PRD/spec with a working SMOKE_CMD.",
    "qa": "Observed verification commands, exit codes, and pass/fail evidence against the acceptance criteria.",
}
_CITED_URL = re.compile(r"https?://[^\s)\]\"'>|`]+")


def _select_evidence(
    artifact: str,
    evidence_block: str,
    source_excerpts: dict[str, str] | None,
    *,
    max_chars: int = 24000,
) -> str:
    chosen: list[str] = []
    used: set[str] = set()
    total = 0
    if source_excerpts:
        by_norm = {u.rstrip("/"): ex for u, ex in source_excerpts.items()}
        for raw in _CITED_URL.findall(artifact):
            url = raw.rstrip(".,;:")
            ex = source_excerpts.get(url) or by_norm.get(url.rstrip("/"))
            if ex and ex not in used and total + len(ex) <= max_chars:
                chosen.append(ex)
                used.add(ex)
                total += len(ex)
    remaining = max_chars - total
    if evidence_block and remaining > 200:
        chosen.append(evidence_block[:remaining])
    return "\n\n".join(chosen).strip()


@dataclass
class AuditVerdict:
    ok: bool
    phase: str
    violations: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    llm_notes: str = ""
    rerun_from: str | None = None
    cascade: bool = True
    fix_prompt: str = ""
    deterministic_ok: bool = True


class Auditor:
    def __init__(
        self,
        session_factory: Any,
        settings: Any,
        events: Any,
        wire: Any = None,
    ) -> None:
        self.session_factory = session_factory
        self.settings = settings
        self.events = events
        self.wire = wire

    async def audit_stage(
        self,
        stage: str,
        *,
        user_prompt: str,
        artifacts: dict[str, str],
        workdir: Path,
        known_sources: set[str] | None = None,
        roots: list[Path] | None = None,
        extracts: dict[str, str] | None = None,
        evidence_block: str = "",
        source_excerpts: dict[str, str] | None = None,
        spike_summaries: list[str] | None = None,
        recalled_memory: str = "",
        parent_id: str | None = None,
    ) -> AuditVerdict:
        violations, warnings = await asyncio.to_thread(
            check_stage_deterministic,
            stage,
            user_prompt=user_prompt,
            artifacts=artifacts,
            workdir=workdir,
            known_sources=known_sources,
            roots=roots,
            extracts=extracts,
            evidence_block=evidence_block,
            smoke_timeout_s=float(getattr(self.settings, "smoke_timeout_s", 60.0)),
        )
        if violations:
            hint = (
                f"\nNote: call write(target='artifact/{stage}', content=...) before audit_stage(stage={stage!r})."
                if any("artifact is missing" in v for v in violations)
                else ""
            )
            fix_prompt = (
                f"Fix these deterministic validation failures in stage '{stage}':\n"
                + "\n".join(f"- {v}" for v in violations)
                + hint
            )
            verdict = AuditVerdict(
                ok=False,
                phase=stage,
                violations=violations,
                warnings=warnings,
                llm_notes="",
                rerun_from=stage,
                cascade=stage in {"implementation", "qa"},
                fix_prompt=fix_prompt,
                deterministic_ok=False,
            )
            self._emit_stage(verdict, parent_id)
            return verdict

        notes = ""
        fixes: list[str] = []
        if self.session_factory and getattr(self.settings, "llm_audit", True):
            try:
                notes = await self._llm_stage_audit(
                    stage,
                    user_prompt,
                    artifacts,
                    workdir,
                    evidence_block,
                    source_excerpts,
                    spike_summaries,
                    recalled_memory,
                )
            except Exception as exc:
                msg = f"llm: auditor model error: {type(exc).__name__}: {exc}"
                violations.append(msg)
                fixes.append(f"- Retry stage audit after resolving model error: {exc}")
            else:
                explicit_pass = False
                for raw_line in notes.splitlines():
                    line = re.sub(r"^\s*(?:[-*]\s+)?\*{0,2}", "", raw_line).strip()
                    line = re.sub(r"\*{1,2}(\s*\|)", r"\1", line)
                    if not line:
                        continue
                    if _STAGE_PASS.match(line):
                        explicit_pass = True
                    elif match := _STAGE_BLOCK.match(line):
                        body = match.group(1).strip()
                        parts_fix = _FIX_SPLIT.split(body, maxsplit=1)
                        reason = parts_fix[0].strip()
                        fix = parts_fix[1].strip() if len(parts_fix) == 2 else ""
                        violations.append(f"llm: {reason}")
                        fixes.append(f"- {fix}" if fix else f"- {reason}")
                    elif match := _STAGE_WARN.match(line):
                        warnings.append(f"llm: {match.group(1).strip()}")
                    elif match := _FINDING_TIER.match(line):
                        tier, reason = match.group(2).upper(), match.group(3).strip()
                        if tier == "BLOCK":
                            violations.append(f"llm: {reason}")
                            fixes.append(f"- {reason}")
                        else:
                            warnings.append(f"llm: {reason}")
                    elif match := _FINDING.match(line):
                        violations.append(f"llm: {match.group(2).strip()}")
                        fixes.append(f"- {match.group(2).strip()}")
                if not violations and not explicit_pass and not warnings:
                    snippet = " ".join(notes.split())[:200] or "(empty reply)"
                    violations.append(f"llm: auditor returned non-PASS verdict: {snippet}")
                    fixes.append(f"- Resolve auditor feedback and re-audit stage '{stage}': {snippet}")

        fix_prompt = "\n".join(fixes)
        verdict = AuditVerdict(
            ok=not violations,
            phase=stage,
            violations=violations,
            warnings=warnings,
            llm_notes=notes,
            rerun_from=stage if violations else None,
            cascade=True,
            fix_prompt=fix_prompt,
            deterministic_ok=True,
        )
        self._emit_stage(verdict, parent_id)
        return verdict

    def _emit_stage(self, verdict: AuditVerdict, parent_id: str | None) -> None:
        payload = {
            "ok": verdict.ok,
            "violations": verdict.violations,
            "warnings": verdict.warnings,
            "llm_notes": verdict.llm_notes,
            "rerun_from": verdict.rerun_from,
            "cascade": verdict.cascade,
            "fix_prompt": verdict.fix_prompt,
            "deterministic_ok": verdict.deterministic_ok,
        }
        self.events.append(
            "audit/verdict", phase=verdict.phase, agent="auditor", parent_id=parent_id, data=payload
        )
        self.events.append(
            "stage/audit",
            phase=verdict.phase,
            agent="auditor",
            parent_id=parent_id,
            data={"stage": verdict.phase, **payload},
        )

    async def _llm_stage_audit(
        self,
        stage: str,
        user_prompt: str,
        artifacts: dict[str, str],
        workdir: Path,
        evidence_block: str = "",
        source_excerpts: dict[str, str] | None = None,
        spike_summaries: list[str] | None = None,
        recalled_memory: str = "",
    ) -> str:
        keys = (
            ("prd", "prd_spec")
            if stage == "prd"
            else ("spec", "prd_spec")
            if stage == "spec"
            else (stage,)
        )
        body = next((artifacts[k] for k in keys if k in artifacts), "")
        trimmed = body.strip()
        if len(trimmed) > 24000:
            trimmed = trimmed[:24000] + "\n... [truncated by auditor view]"
        parts = [
            f"## Stage: {stage}",
            f"## Stage scope\n{_STAGE_SCOPE.get(stage, 'Stage deliverable.')}",
            "## Verbatim user request",
            user_prompt,
            f"## Stage artifact ({stage})",
            trimmed or "(missing)",
        ]
        if stage == "implementation":
            if prd := artifacts.get("prd", "").strip():
                parts.append(f"## PRD reference\n{prd[:6000]}")
            if spec := artifacts.get("spec", "").strip():
                parts.append(f"## Spec reference\n{spec[:8000]}")
            file_paths = (
                sorted(
                    p
                    for p in workdir.rglob("*")
                    if p.is_file() and "__pycache__" not in p.parts
                )
                if workdir.is_dir()
                else []
            )
            rel_names = [str(p.relative_to(workdir)) for p in file_paths]
            parts.append("## Workdir files\n" + ("\n".join(rel_names) or "(none)"))
            code_budget = 16000
            excerpts: list[str] = []
            for p, rel in zip(file_paths, rel_names):
                if code_budget <= 0:
                    break
                try:
                    raw = p.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                chunk = raw[: min(4000, code_budget)]
                excerpts.append(f"### {rel}\n{chunk}")
                code_budget -= len(chunk)
            if excerpts:
                parts.append("## Workdir source excerpts\n" + "\n\n".join(excerpts))
        selected_evidence = _select_evidence(trimmed, evidence_block, source_excerpts)
        parts.append(f"## Web evidence excerpts\n{selected_evidence or '(none)'}")
        parts.append("## Spike summaries\n" + ("\n".join(spike_summaries) if spike_summaries else "(none)"))
        if recalled_memory.strip():
            parts.append(f"## Recalled memories\n{recalled_memory.strip()[:6000]}")
        parts.append("Judge only this stage. Reply PASS, or BLOCK/WARN lines as instructed.")
        prompt = "\n".join(parts)
        _, model = resolve_role_model(self.settings, "auditor")
        session = self.session_factory(
            self.settings,
            role="auditor",
            system_prompt=_STAGE_SYSTEM,
            model=model,
            read_only=True,
            no_tools=True,
        )
        try:
            reply = "".join([delta.text async for delta in session.stream_send(prompt) if delta.kind == "text"])
        finally:
            await session.aclose()
        if self.wire:
            self.wire.save("auditor", f"audit:{stage}", prompt, reply)
        return reply

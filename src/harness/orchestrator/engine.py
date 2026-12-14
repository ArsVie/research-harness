"""Real Streaming Orchestrator Agent: zero modes, native tools, /swarm team control, per-stage audit."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..audit.auditor import Auditor
from ..audit.friction import run_friction_audit
from ..audit.rules import validate_response
from ..config import Settings, escalate_tier, resolve_role_model, resolve_role_tier, resolve_role_tool_budget
from ..hooks.registry import HookRegistry
from ..memory.store import MemoryStore
from ..observability.errors import capture_exception
from ..observability.events import EventLog, derive_metrics, derive_tasks, derive_threads, read_events
from ..observability.wire import WireDump
from ..phases.base import RunContext, RunEnvelope, save_artifact
from ..runtime.factory import SessionFactory, make_replay_factory, make_session
from ..runtime.protocol import AgentSession
from .board import SharedBoard
from .snapshots import diff_snapshot, list_snapshots, rollback_snapshot, save_snapshot
from .steer import SteeringHub
from .tasks import TaskTracker
from .team import TeamManager
from .tools import ORCHESTRATOR_TOOLS, format_tool_output

STAGE_ORDER = ("planning", "prd", "spec", "implementation", "qa")
_ARTIFACT_FILES = {
    "planning": "plan.md",
    "prd": "prd.md",
    "spec": "spec.md",
    "prd_spec": "prd_spec.md",
    "implementation": "implementation.md",
    "qa": "qa.md",
}

_ORCHESTRATOR_SYSTEM = """You are a research and software engineering orchestrator with a team of specialist experts.

First match your workflow to the user's intent:
- Pure research, comparison, or SOTA questions (e.g. "What is current SOTA for MCP tool architecture?"): spawn parallel `research` scouts (`fast`) — and `experiment` experts when empirical spikes help — to gather grounded sources, then answer directly with citations — do not run PRD, spec, implementation, or QA.
- Unclear or underspecified requests where the goal, scope, or deliverable is ambiguous: ask 1–3 brief, concrete clarifying questions before committing to a full pipeline.
- Clear build or engineering tasks: carry the work through planning, PRD, spec, implementation, and QA:
- `research` scouts (spawn multiple in parallel for distinct angles, omitting `tier` so they run on `fast`): research files, web, and papers to gather grounded facts, options, trade-offs, open risks/spikes, and cited sources onto `board/planning/*` — then you synthesize and save `artifact/planning` at architectural level (leave API contracts and code to later stages).
- `prd_spec` (single expert): consolidate the PRD (user goals, scope, behaviors, acceptance criteria) and Technical Spec (file/module layout, data structures, interfaces/contracts, test & smoke plan), running `run_spike` to verify risky technical assumptions before locking the spec.
- `implementation` experts (parallel workers need disjoint `owned_files`): write production code and automated tests into `workdir` matching `../artifacts/prd.md` and `../artifacts/spec.md`.
- `qa` expert: run real verification tests/commands against `workdir` and report observed commands, exit codes, and results.
- Track work with `tasks` and share working notes on `board/<stage>/<section>` via `write` / `read`.
- Only you save stage artifacts: at the end of each stage (`planning`, `prd`, `spec`, `implementation`, `qa`), save `artifact/<stage>` with `write` (in planning/prd/spec tag only the 3–6 load-bearing architectural or factual decisions as `PIVOTAL: <claim> -> <https://... | exp:<id> | mem:<id> | inference(<basis>): <reason> | file-path>`, leaving routine API/UI details untagged; include `SMOKE_CMD: ...` in implementation) and run `audit_stage`. Experts write to the board or return their output in their reply, and read saved artifacts on disk at `../artifacts/{plan,prd,spec,implementation,qa}.md` (relative to their workdir cwd) and board notes via `board(action="read", stage=..., section=...)`.
- Advance immediately when `audit_stage` returns `ok=true` (do not re-audit a passed stage just to chase `WARN` findings). On failure, fix and re-audit (steer or message the expert via `expert(action="message")`, or `expert(action="kill")` + fresh `spawn_expert` on `deep` if stuck), pausing with `run(action="snapshot")` and a summary only when `requires_user_approval=true`.

Expert tool capabilities (all file reads/searches are confined to workdir, run_dir, and any mounted --root dirs):
- `research`: read/ls/find/grep, web search/fetch, tasks, board
- `prd_spec`: read/ls/find/grep, web search/fetch, run_spike (Python), tasks, board
- `experiment`: read/ls/find/grep, run_spike (Python), tasks, board
- `implementation`: read/ls/find/grep, edit/write (confined to workdir and owned_files), tasks, board
- `qa`: read/ls/find/grep, bash/powershell (verification), tasks, board

For questions, follow-up changes, user steering updates, or casual messages, reply directly — inspecting artifacts, files, or the board with `read`, steering or messaging the relevant expert via `expert(action="message")` (or spawning a fresh one with the updated brief), and citing real paths, artifacts, or spikes. Format web citations as concise markdown links (`[title](https://...)`) rather than raw URLs."""


class StreamingOrchestrator:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        session_factory: SessionFactory | None = None,
        hooks: HookRegistry | None = None,
        memory: MemoryStore | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.session_factory = session_factory or make_session
        self.hooks = hooks or HookRegistry()
        self._owns_memory = memory is None
        self.memory = memory or MemoryStore(self.settings.memory_db)
        self.run_id = ""
        self.ctx: RunContext | None = None
        self.events: EventLog | None = None
        self.steerer: SteeringHub | None = None
        self.board: SharedBoard | None = None
        self.tasks: TaskTracker | None = None
        self.team: TeamManager | None = None
        self._orch_session: AgentSession | None = None
        self.auto_rerun: bool = self.settings.auto_rerun
        self.pending_rerun: dict[str, Any] | None = None
        self._last_stage_sig: dict[str, tuple[str, ...]] = {}
        self._stage_failures: dict[str, int] = {}
        self._failed_stages: set[str] = set()
        self._started_stages: set[str] = set()
        self._audited_stages: set[str] = set()
        self._qa_impl_cycles: int = 0
        self._qa_ran_since_impl: bool = False
        self._qa_impl_extra: int = 0
        self._prior_memory = ""
        self._roots: tuple[Path, ...] = ()
        self._turn_count = 0
        self._turn_state: dict[str, Any] = {}
        self._turn_lock = asyncio.Lock()
        self._busy = False

    def set_auto_rerun(self, enabled: bool) -> bool:
        self.auto_rerun = bool(enabled)
        return self.auto_rerun

    async def send(
        self,
        message: str,
        *,
        roots: list[Path] | None = None,
        auto_rerun: bool | None = None,
        friction_audit: bool | None = None,
        extracts: dict[str, str] | None = None,
        max_steps: int | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Sole zero-mode streaming entry point: talk naturally to the Orchestrator."""
        if not message or not message.strip():
            if self.events:
                ev = self.events.append(
                    "response/validation",
                    agent="orchestrator",
                    data={"ok": False, "violations": ["user prompt is empty"]},
                )
                yield ev
            yield {"kind": "chunk", "agent": "orchestrator", "data": {"text": "Please provide a message.\n"}}
            return

        if self._busy:
            await self.steer("orchestrator", message)
            if self.events and (evs := self.events.read()):
                yield evs[-1]
            return
        self._busy = True
        if friction_audit and self.ctx is None:
            self.settings = replace(self.settings, enable_friction_audit=True)
        self._ensure_run(message, roots, extracts)
        start_events = self.events
        assert start_events is not None
        queue = start_events.subscribe()
        turn_ev = start_events.append("turn/start", agent="orchestrator", data={"message": message})

        if self.pending_rerun and (pending_stage := str(self.pending_rerun.get("from") or "")):
            self._stage_failures.pop(pending_stage, None)
        step_budget = (
            resolve_role_tool_budget(self.settings, "orchestrator")
            if max_steps is None
            else max_steps
        )

        async def work() -> None:
            async with self._turn_lock:
                try:
                    await self._orchestrate_turn(
                        message, turn_id=turn_ev["id"], auto_rerun=auto_rerun, max_steps=step_budget
                    )
                except Exception as exc:
                    err = capture_exception(
                        exc, agent="orchestrator", phase="orchestrator", cause_event_id=turn_ev["id"]
                    )
                    if self.events:
                        self.events.append("exception", agent="orchestrator", data=err, parent_id=turn_ev["id"])
                        self.events.append(
                            "chunk",
                            agent="orchestrator",
                            data={"text": f"\nOrchestrator error: {type(exc).__name__}: {exc}\n"},
                            parent_id=turn_ev["id"],
                        )
                    await self.hooks.run(
                        "on_error",
                        {"ctx": self.ctx, "agent": "orchestrator", "phase": "orchestrator", "error": err},
                    )
                finally:
                    self._busy = False
                    if self.events:
                        self.events.append("turn/end", agent="orchestrator", data={}, parent_id=turn_ev["id"])

        task = asyncio.create_task(work())
        try:
            while True:
                try:
                    yield await asyncio.wait_for(queue.get(), timeout=0.1)
                    continue
                except asyncio.TimeoutError:
                    pass
                if task.done() and queue.empty():
                    break
            while not queue.empty():
                yield queue.get_nowait()
            if task.exception():
                raise task.exception()
        finally:
            if not task.done():
                task.cancel()
                self._busy = False
            start_events.unsubscribe(queue)
            if self.events and self.events is not start_events:
                self.events.unsubscribe(queue)

    def _ensure_run(
        self,
        initial_prompt: str,
        roots: list[Path] | None = None,
        extracts: dict[str, str] | None = None,
    ) -> None:
        if self.ctx is None:
            self._new_run(initial_prompt, roots, extracts)
            return
        if not self.ctx.artifacts and not (self.team and self.team.threads) and not self.list_workdir_files():
            self.ctx.envelope = replace(self.ctx.envelope, user_prompt=initial_prompt)
        if roots:
            merged = tuple(dict.fromkeys((*self.ctx.envelope.roots, *(Path(r) for r in roots))))
            self.ctx.envelope = replace(self.ctx.envelope, roots=merged)
            self._roots = merged

    def _new_run(
        self,
        prompt: str,
        roots: list[Path] | None = None,
        extracts: dict[str, str] | None = None,
        *,
        keep_session: bool = False,
    ) -> None:
        carry_subs = set(self.events._subs) if self.events is not None else set()
        if self.events is not None:
            self.events.close()
        self.run_id = uuid.uuid4().hex[:12]
        run_dir = Path(self.settings.runs_dir) / self.run_id
        workdir = run_dir / "workdir"
        workdir.mkdir(parents=True, exist_ok=True)
        self.events = EventLog(self.run_id, run_dir)
        self.events._subs.update(carry_subs)
        self.steerer = SteeringHub(self.events)
        self.board = SharedBoard(run_dir, self.events)
        self.tasks = TaskTracker(self.events)
        self.pending_rerun = None
        self._last_stage_sig = {}
        self._stage_failures = {}
        self._failed_stages = set()
        self._started_stages = set()
        self._audited_stages = set()
        self._qa_impl_cycles = 0
        self._qa_ran_since_impl = False
        self._qa_impl_extra = 0
        self._turn_count = 0
        self._roots = tuple(Path(r) for r in (roots or ()))
        self.ctx = RunContext(
            envelope=RunEnvelope(self.run_id, prompt, self._roots, dict(extracts or {})),
            settings=self.settings,
            run_dir=run_dir,
            workdir=workdir,
            events=self.events,
            wire=WireDump(run_dir / "wire"),
            hooks=self.hooks,
            memory=self.memory,
            steerer=self.steerer,
            session_factory=self.session_factory,
            artifacts={},
            known_sources=set(),
            spike_summaries=[],
            evidence_block="",
        )
        self.team = TeamManager(self.ctx, self.board, self.tasks)
        self._prior_memory = ""
        if keep_session and self._orch_session is not None:
            self.steerer.register("orchestrator", self._orch_session)
            return
        _, orch_model = resolve_role_model(self.settings, "orchestrator")
        self._orch_session = self.session_factory(
            self.settings,
            role="orchestrator",
            system_prompt=_ORCHESTRATOR_SYSTEM,
            model=orch_model,
            cwd=workdir,
            read_only=True,
            no_tools=True,
            tools=ORCHESTRATOR_TOOLS,
            tool_handler=self._handle_tool,
        )

    def _recall_memory(self, query: str) -> str:
        blocks: list[str] = []
        ctx_mem = self.memory.format_context(query, limit=self.settings.memory_k)
        if ctx_mem:
            blocks.append(ctx_mem)
        recent = self.memory.recent(limit=3, kind="conclusion")
        if recent:
            lines = [f"- `mem:{r['id']}` {r['title']} — {' '.join(r['body'].split())[:220]}" for r in recent]
            blocks.append("## Recent Workflow Lessons\n" + "\n".join(lines))
        combined = "\n\n".join(blocks)
        if combined and self.events:
            self.events.append("memory/recalled", agent="orchestrator", data={"chars": len(combined)})
        return combined

    def _turn_prompt(self, message: str) -> str:
        self._turn_count += 1
        if self._turn_count == 1:
            context: list[str] = []
            if self.ctx.envelope.roots:
                context.append(f"Local roots: {', '.join(str(r) for r in self.ctx.envelope.roots)}")
            if self._prior_memory:
                context.append(self._prior_memory)
            return "\n\n".join([*context, message]) if context else message
        summary = {
            "artifacts": sorted(self.ctx.artifacts),
            "workdir_files": self.list_workdir_files(),
            "threads": {n: t.state for n, t in (self.team.threads if self.team else {}).items()},
            "tasks": self.tasks.list() if self.tasks else [],
            "pending_rerun": self.pending_rerun,
        }
        return f"## Current Run State\n{json.dumps(summary, default=str)}\n\n## User Message\n{message}"

    async def _orchestrate_turn(
        self,
        message: str,
        *,
        turn_id: str,
        auto_rerun: bool | None,
        max_steps: int,
    ) -> None:
        session = self._orch_session
        assert session is not None and self.events is not None and self.steerer is not None
        self.steerer.register("orchestrator", session)
        orch_tier = resolve_role_tier(self.settings, "orchestrator")
        start_ev = self.events.append(
            "agent/start",
            phase="orchestrator",
            agent="orchestrator",
            data={"prompt": message, "tier": orch_tier},
            parent_id=turn_id,
        )
        aid = start_ev["id"]
        if self._turn_count == 0 and not self._prior_memory:
            self._prior_memory = self._recall_memory(message)
        cur_prompt = self._turn_prompt(message)
        steers = self.steerer.drain("orchestrator")
        if steers:
            cur_prompt += "\n\n## User Steering Update\n" + "\n".join(steers)
        entry = {"ctx": self.ctx, "agent": "orchestrator", "phase": "orchestrator", "prompt": cur_prompt}
        await self.hooks.run("before_agent", entry)
        self._turn_state = {
            "aid": aid,
            "auto_rerun": auto_rerun,
            "max_steps": max_steps,
            "steps": 0,
            "t0": time.monotonic(),
            "mutated": False,
        }
        final_prose = ""
        stats: dict[str, Any] = {}
        try:
            final_prose, stats = await self._stream_once(session, cur_prompt, aid)
            mutated = bool(self._turn_state.get("mutated"))

            if self.settings.enable_friction_audit and self.ctx.artifacts and mutated:
                await self.run_friction()

            workdir_files = self.list_workdir_files()
            artifacts_list = list(self.ctx.artifacts) + workdir_files
            is_followup = self._turn_count > 1 and not mutated and bool(artifacts_list)
            problems = validate_response(
                message,
                final_prose or "Done.",
                mode="question" if is_followup else "",
                available_artifacts=artifacts_list,
                known_sources=self.ctx.known_sources,
                workdir_files=workdir_files,
            )
            self.events.append(
                "response/validation",
                agent="orchestrator",
                data={"ok": not problems, "violations": problems, "attempt": 1, "question": message},
                parent_id=aid,
            )
            if problems and (is_followup or any("unknown spike" in p for p in problems)):
                retry_prompt = (
                    f"# Previous Answer (FAILED validation)\nViolations: {'; '.join(problems)}\n"
                    f"Available artifacts: {', '.join(sorted(self.ctx.artifacts)) or '(none)'}\n"
                    f"Workdir files: {', '.join(workdir_files) or '(none)'}\n"
                    f"Known sources: {', '.join(sorted(self.ctx.known_sources)) or '(none)'}\n"
                    f"Revise your answer to '{message}' citing ONLY real existing artifacts, files, or spikes."
                )
                final_prose, stats = await self._stream_once(session, retry_prompt, aid)
                problems = validate_response(
                    message,
                    final_prose or "Done.",
                    mode="question" if is_followup else "",
                    available_artifacts=artifacts_list,
                    known_sources=self.ctx.known_sources,
                    workdir_files=workdir_files,
                )
                self.events.append(
                    "response/validation",
                    agent="orchestrator",
                    data={"ok": not problems, "violations": problems, "attempt": 2, "question": message},
                    parent_id=aid,
                )
                if problems:
                    warn = f"\n\n[Response Validation Warning: {'; '.join(problems)}]\n"
                    self.events.append(
                        "chunk", phase="orchestrator", agent="orchestrator", data={"text": warn}, parent_id=aid
                    )
        finally:
            self.steerer.unregister("orchestrator")
            self.events.append(
                "agent/end",
                phase="orchestrator",
                agent="orchestrator",
                data={"stats": stats, "chars": len(final_prose)},
                parent_id=aid,
            )
            await self.hooks.run("after_agent", {**entry, "stats": stats, "response": final_prose})

    async def _stream_once(
        self, session: AgentSession, prompt: str, aid: str
    ) -> tuple[str, dict[str, Any]]:
        chunks: list[str] = []
        async for delta in session.stream_send(prompt):
            if delta.kind == "text":
                chunks.append(delta.text)
                self.events.append(
                    "chunk",
                    phase="orchestrator",
                    agent="orchestrator",
                    data={"text": delta.text},
                    parent_id=aid,
                )
            elif delta.kind == "thinking" and delta.text:
                self.events.append(
                    "thinking",
                    phase="orchestrator",
                    agent="orchestrator",
                    data={"text": delta.text},
                    parent_id=aid,
                )
        reply = session.last_reply
        prose = (reply.text if reply and reply.text else "".join(chunks)).strip()
        stats = await session.stats()
        self.ctx.wire.save(
            "orchestrator",
            "orchestrator",
            prompt,
            {
                "text": prose,
                "stats": stats,
                "tool_calls": reply.tool_calls if reply else [],
            },
        )
        return prose, stats

    def _note_rerun(self, stage: str, parent_id: str | None) -> None:
        stage = (stage or "").strip().lower()
        targets = ("prd", "spec") if stage == "prd_spec" else (stage,)
        for key in targets:
            if key in self._failed_stages:
                self._failed_stages.discard(key)
                self.events.append(
                    "rerun",
                    phase=key,
                    agent="orchestrator",
                    data={"from": key, "attempt": self._stage_failures.get(key, 1)},
                    parent_id=parent_id,
                )

    def _mark_stage_start(self, stage: str, parent_id: str | None) -> None:
        stage = (stage or "").strip().lower()
        self._note_rerun(stage, parent_id)
        if stage and stage not in self._started_stages:
            self._started_stages.add(stage)
            self.events.append("phase/start", phase=stage, agent="orchestrator", parent_id=parent_id)

    async def _handle_tool(self, name: str, args: dict[str, Any]) -> Any:
        state = self._turn_state
        state["steps"] = int(state.get("steps", 0)) + 1
        step = state["steps"]
        max_steps = int(state.get("max_steps", self.settings.max_steps))
        elapsed = time.monotonic() - float(state.get("t0", time.monotonic()))
        budget = f"step {step}/{max_steps}, {elapsed:.1f}s"
        if step > max_steps:
            return format_tool_output(
                {"ok": False, "error": "step budget reached; summarize current progress"},
                budget=budget,
            )
        turn_id = state.get("aid")
        auto_rerun = state.get("auto_rerun")
        if name in {"spawn_expert", "write", "audit_stage"} or (
            name == "run" and str(args.get("action") or "").lower() in {"rollback", "new"}
        ):
            state["mutated"] = True
        await self.hooks.run(
            "before_tool",
            {"ctx": self.ctx, "agent": "orchestrator", "tool": name, "args": args},
        )
        self.events.append(
            "tool/call",
            phase="orchestrator",
            agent="orchestrator",
            data={"name": name, "args": args},
            parent_id=turn_id,
        )
        res = await self._exec_tool(name, args, turn_id=turn_id, auto_rerun=auto_rerun)
        self.events.append(
            "tool/result",
            phase="orchestrator",
            agent="orchestrator",
            data={"name": name, "text": json.dumps(res, default=str)[:500]},
            parent_id=turn_id,
        )
        await self.hooks.run(
            "after_tool",
            {"ctx": self.ctx, "agent": "orchestrator", "tool": name, "result": res},
        )
        return format_tool_output(res, budget=budget)

    def _check_qa_impl_cycle(self, role: str, turn_id: str | None) -> dict[str, Any] | None:
        if role == "qa":
            self._qa_ran_since_impl = True
            return None
        if role != "implementation" or not self._qa_ran_since_impl:
            return None
        base_limit = int(getattr(self.settings, "max_qa_impl_cycles", 3))
        if base_limit <= 0:
            self._qa_impl_cycles += 1
            self._qa_ran_since_impl = False
            return None
        effective = base_limit + self._qa_impl_extra
        if self._qa_impl_cycles >= effective:
            msg = (
                f"QA <-> implementation cycle limit ({self._qa_impl_cycles}/{effective}) reached; "
                "pause, snapshot, summarize remaining defects, and ask the user whether to continue or accept as-is."
            )
            self.pending_rerun = {
                "from": "implementation",
                "violations": [f"QA <-> implementation cycle limit ({self._qa_impl_cycles}/{effective}) reached"],
                "fix_prompt": "Run one more implementation fix cycle to resolve the remaining QA defects.",
                "stuck": False,
                "exhausted": True,
                "qa_impl_limit": True,
                "attempts": self._qa_impl_cycles,
            }
            self.events.append(
                "rerun/pending",
                phase="implementation",
                agent="orchestrator",
                data=self.pending_rerun,
                parent_id=turn_id,
            )
            return {
                "ok": False,
                "requires_user_approval": True,
                "qa_impl_cycles": self._qa_impl_cycles,
                "max_qa_impl_cycles": effective,
                "error": msg,
            }
        self._qa_impl_cycles += 1
        self._qa_ran_since_impl = False
        return None

    async def _exec_tool(
        self,
        name: str,
        args: dict[str, Any],
        *,
        turn_id: str | None,
        auto_rerun: bool | None,
    ) -> Any:
        try:
            if name == "spawn_expert":
                role = str(args.get("role", ""))
                if self.pending_rerun:
                    return {
                        "ok": False,
                        "requires_user_approval": True,
                        "error": (
                            f"Pending user approval for stage '{self.pending_rerun.get('from', '')}'; "
                            "wait for the user to approve or decline before spawning new experts."
                        ),
                    }
                if (
                    getattr(self.settings, "enforce_stages", True)
                    and role == "implementation"
                    and "spec" not in self._audited_stages
                ):
                    return {
                        "ok": False,
                        "error": (
                            "Cannot spawn implementation before stage 'spec' passes audit_stage. "
                            "Complete and audit planning -> prd -> spec first."
                        ),
                    }
                if blocked := self._check_qa_impl_cycle(role, turn_id):
                    return blocked
                self._mark_stage_start(role, turn_id)
                result = await self.team.spawn(
                    role,
                    str(args.get("name", "")),
                    str(args.get("brief", "")),
                    task_id=str(args.get("task_id", "")),
                    owned_files=args.get("owned_files"),
                    tier=args.get("tier") or None,
                    parent_id=turn_id,
                )
                if (
                    role == "qa"
                    and "implementation" not in self._audited_stages
                    and isinstance(result, dict)
                ):
                    result["reminder"] = (
                        "Stage 'implementation' has not been audited yet — save artifact/implementation "
                        "and call audit_stage(stage='implementation')."
                    )
                return result
            if name == "expert":
                action = str(args.get("action") or "status").strip().lower()
                if action == "message":
                    target_name = str(args.get("name", ""))
                    if th := self.team.threads.get(target_name):
                        if blocked := self._check_qa_impl_cycle(th.role, turn_id):
                            return blocked
                        self._note_rerun(th.role, turn_id)
                    return await self.team.message(
                        target_name, str(args.get("message", "")), parent_id=turn_id
                    )
                if action == "kill":
                    return await self.team.kill(str(args.get("name", "")), parent_id=turn_id)
                return self.team.status()
            if name == "tasks":
                action = str(args.get("action") or "list").strip().lower()
                if action == "create":
                    return self.tasks.create(
                        str(args.get("title", "")),
                        stage=str(args.get("stage", "planning")),
                        owner=str(args.get("owner", "")),
                        depends_on=args.get("depends_on"),
                        artifact=str(args.get("artifact", "")),
                        task_id=str(args.get("task_id", "")),
                        parent_id=turn_id,
                    )
                if action == "update":
                    return self.tasks.update(
                        str(args.get("task_id", "")),
                        status=args.get("status") or None,
                        owner=args.get("owner") or None,
                        notes=str(args.get("notes", "")),
                        artifact=args.get("artifact") or None,
                        increment_attempt=bool(args.get("increment_attempt", False)),
                        parent_id=turn_id,
                    )
                return self.tasks.list(
                    stage=args.get("stage") or None, status=args.get("status") or None
                )
            if name == "read":
                path = str(args.get("path") or "").strip()
                if not path:
                    return {
                        "artifacts": sorted(self.ctx.artifacts),
                        "board": self.board.list_sections(),
                        "workdir_files": self.list_workdir_files(),
                    }
                return self._read_any(path)
            if name == "write":
                return self._write_target(args, turn_id=turn_id)
            if name == "audit_stage":
                return await self._audit_stage(
                    str(args.get("stage", "")), turn_id=turn_id, auto_rerun=auto_rerun
                )
            if name == "run":
                action = str(args.get("action") or "").strip().lower()
                if action == "snapshot":
                    return self._snapshot(str(args.get("reason") or "snapshot"), parent_id=turn_id)
                if action == "diff":
                    return self.diff_snapshot(args.get("version") or None)
                if action == "rollback":
                    return self.rollback(str(args.get("version", "")))
                if action == "friction":
                    return await self.run_friction()
                if action == "new":
                    prompt = str(args.get("prompt") or self.ctx.envelope.user_prompt)
                    if self.team is not None:
                        await self.team.aclose_all()
                    self._new_run(prompt, list(self._roots), keep_session=True)
                    return {"ok": True, "run_id": self.run_id}
                return {"ok": False, "error": f"unknown run action: {action}"}
            return {"ok": False, "error": f"unknown tool: {name}"}
        except Exception as exc:
            err = capture_exception(exc, agent="orchestrator", phase=name, cause_event_id=turn_id)
            self.events.append("exception", phase=name, agent="orchestrator", data=err, parent_id=turn_id)
            await self.hooks.run(
                "on_error", {"ctx": self.ctx, "agent": "orchestrator", "phase": name, "error": err}
            )
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _write_target(self, args: dict[str, Any], *, turn_id: str | None) -> dict[str, Any]:
        target = str(args.get("target") or "").strip().lstrip("./")
        content = str(args.get("content", ""))
        if not content.strip() and args.get("from_expert"):
            th = self.team.threads.get(str(args["from_expert"]))
            content = th.last_output if th else ""
        elif not content.strip() and args.get("from_board"):
            content = self.board.read(str(args["from_board"]))

        if target.startswith("board/"):
            rest = target[len("board/"):]
            stage, _, section = rest.partition("/")
            path = self.board.write(
                stage or "notes",
                section or "orchestrator",
                content,
                agent="orchestrator",
                parent_id=turn_id,
            )
            return {"ok": True, "target": target, "path": str(path), "chars": len(content)}

        if target.startswith("artifact/"):
            stage = target[len("artifact/"):].strip().lower()
        elif target.lower() in _ARTIFACT_FILES or target in _ARTIFACT_FILES.values():
            stage = next(
                (k for k, fn in _ARTIFACT_FILES.items() if target in {k, fn}),
                target.lower(),
            )
        elif "/" in target:
            stage, _, section = target.partition("/")
            path = self.board.write(stage, section, content, agent="orchestrator", parent_id=turn_id)
            return {"ok": True, "target": f"board/{target}", "path": str(path), "chars": len(content)}
        else:
            stage = target.lower() or "planning"

        self._mark_stage_start(stage, turn_id)
        filename = str(args.get("filename") or _ARTIFACT_FILES.get(stage, f"{stage}.md"))
        path = save_artifact(self.ctx, stage, filename, content)
        out: dict[str, Any] = {"ok": True, "stage": stage, "path": str(path), "chars": len(content)}
        if stage == "spec" and "prd" in self.ctx.artifacts and "prd" not in self._audited_stages:
            out["reminder"] = "Stage 'prd' has not been audited yet — call audit_stage(stage='prd')."
        return out

    async def _audit_stage(
        self, stage: str, *, turn_id: str | None, auto_rerun: bool | None
    ) -> dict[str, Any]:
        ctx = self.ctx
        self._note_rerun(stage, turn_id)
        auditor = Auditor(self.session_factory, self.settings, ctx.events, ctx.wire)
        verdict = await auditor.audit_stage(
            stage,
            user_prompt=ctx.envelope.user_prompt,
            artifacts=ctx.artifacts,
            workdir=ctx.workdir,
            known_sources=ctx.known_sources,
            roots=[*ctx.envelope.roots, ctx.run_dir, ctx.workdir],
            extracts=ctx.envelope.extracts,
            evidence_block=ctx.evidence_block,
            source_excerpts=ctx.source_excerpts,
            spike_summaries=ctx.spike_summaries,
            recalled_memory=self._prior_memory,
            parent_id=turn_id,
        )
        await self.hooks.run("on_audit", {"ctx": ctx, "verdicts": [verdict]})
        self.events.append(
            "phase/end",
            phase=stage,
            agent="auditor",
            data={"ok": verdict.ok},
            parent_id=turn_id,
        )
        if not verdict.ok:
            self._started_stages.discard(stage)
        use_auto = self.auto_rerun if auto_rerun is None else auto_rerun
        stuck = False
        exhausted = False
        failures = 0
        if not verdict.ok:
            sig = tuple(sorted(verdict.violations))
            stuck = self._last_stage_sig.get(stage) == sig
            self._last_stage_sig[stage] = sig
            failures = self._stage_failures.get(stage, 0) + 1
            self._stage_failures[stage] = failures
            self._failed_stages.add(stage)
            exhausted = failures > max(0, int(self.settings.max_reruns))
        else:
            self._last_stage_sig.pop(stage, None)
            self._stage_failures.pop(stage, None)
            self._failed_stages.discard(stage)
            self._audited_stages.add(stage)
            self.pending_rerun = None
            match_stages = {stage, "prd_spec"} if stage == "spec" else {stage}
            for task in self.tasks.list():
                if task.get("stage") in match_stages and task.get("status") == "in_progress":
                    self.tasks.update(task["id"], status="done", parent_id=turn_id)
        requires_approval = (
            (not verdict.ok)
            and ((verdict.deterministic_ok and not use_auto) or stuck or exhausted)
        )
        if requires_approval:
            self.pending_rerun = {
                "from": stage,
                "violations": verdict.violations,
                "fix_prompt": verdict.fix_prompt,
                "stuck": stuck,
                "exhausted": exhausted,
                "attempts": failures,
            }
            self.events.append(
                "rerun/pending",
                phase=stage,
                agent="orchestrator",
                data=dict(self.pending_rerun),
                parent_id=turn_id,
            )
        stage_tier = resolve_role_tier(self.settings, stage)
        return {
            "ok": verdict.ok,
            "stage": stage,
            "deterministic_ok": verdict.deterministic_ok,
            "violations": verdict.violations,
            "warnings": verdict.warnings,
            "fix_prompt": verdict.fix_prompt,
            "attempts": failures,
            "max_reruns": self.settings.max_reruns,
            "stuck": stuck,
            "exhausted": exhausted,
            "recommended_tier": escalate_tier(stage_tier) if (stuck or exhausted) else stage_tier,
            "requires_user_approval": requires_approval,
        }

    def _read_any(self, name: str) -> str:
        if not name or self.ctx is None:
            return "(not found)"
        clean = name.strip().lstrip("./")
        if clean == "board":
            return self.board.read() if self.board else "(empty)"
        if clean.startswith("board/") and self.board:
            rest = clean[len("board/"):]
            st, _, sec = rest.partition("/")
            sec = sec[:-3] if sec.endswith(".md") else sec
            return self.board.read(st or None, sec or None) or f"(not found: {name})"
        if clean.startswith("artifact/"):
            clean = clean[len("artifact/"):]
        if clean in self.ctx.artifacts:
            return self.ctx.artifacts[clean]
        stem = Path(clean).stem.lower()
        if stem in self.ctx.artifacts:
            return self.ctx.artifacts[stem]
        for k, fname in _ARTIFACT_FILES.items():
            if clean == fname and k in self.ctx.artifacts:
                return self.ctx.artifacts[k]
        root = self.ctx.workdir.resolve()
        target = (root / clean).resolve()
        if target.is_relative_to(root) and target.is_file():
            return target.read_text(encoding="utf-8", errors="replace")[:16000]
        if self.board and "/" in clean:
            st, _, sec = clean.partition("/")
            if text := self.board.read(st, sec):
                return text
        return f"(not found: {name})"

    def _snapshot(self, reason: str, *, parent_id: str | None = None) -> dict[str, Any]:
        meta = save_snapshot(self.ctx.run_dir, self.ctx.workdir, reason=reason)
        self.events.append("snapshot", agent="orchestrator", data=meta, parent_id=parent_id)
        return meta

    def list_snapshots(self) -> list[dict[str, Any]]:
        return list_snapshots(self.ctx.run_dir) if self.ctx else []

    def diff_snapshot(self, version: str | None = None) -> str:
        if self.ctx is None:
            return "(no active run)"
        return diff_snapshot(self.ctx.run_dir, self.ctx.workdir, version)

    def rollback(self, version: str) -> dict[str, Any]:
        ctx = self.ctx
        if ctx is None:
            raise FileNotFoundError("no active run")
        self._snapshot(f"before rollback to {version}")
        result = rollback_snapshot(ctx.run_dir, ctx.workdir, version)
        for name, filename in _ARTIFACT_FILES.items():
            path = ctx.run_dir / "artifacts" / filename
            if path.is_file():
                ctx.artifacts[name] = path.read_text(encoding="utf-8")
            else:
                ctx.artifacts.pop(name, None)
        self.pending_rerun = None
        self.events.append("rollback", agent="orchestrator", data=result)
        return result

    async def replay_run(
        self, source_run_dir: Path, *, auto_rerun: bool | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        source = Path(source_run_dir)
        events = read_events(source / "events.jsonl")
        prompt = next(
            (
                (e.get("data") or {}).get("message")
                for e in events
                if e.get("kind") == "turn/start" and (e.get("data") or {}).get("message")
            ),
            None,
        )
        if not prompt:
            raise ValueError(f"no turn/start prompt found in {source}")
        original_factory, original_settings = self.session_factory, self.settings
        try:
            self.session_factory = make_replay_factory(source)
            self.settings = replace(self.settings, enable_web_search=False)
            await self.aclose_sessions()
            self.ctx = None
            async for ev in self.send(prompt, auto_rerun=auto_rerun):
                yield ev
        finally:
            self.session_factory, self.settings = original_factory, original_settings

    async def fork_from(
        self,
        source_run_dir: Path,
        *,
        from_ref: str | None = None,
        from_phase: str | None = None,
        up_to_seq: int | None = None,
        message: str = "",
        provider: str | None = None,
        model: str | None = None,
        auto_rerun: bool | None = None,
        llm_audit: bool | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        source = Path(source_run_dir)
        if from_ref:
            if from_ref.isdigit():
                up_to_seq = int(from_ref)
            else:
                from_phase = from_ref
        source_events = read_events(source / "events.jsonl")
        prompt = next(
            (
                (e.get("data") or {}).get("message")
                for e in source_events
                if e.get("kind") == "turn/start" and (e.get("data") or {}).get("message")
            ),
            None,
        )
        if not prompt:
            raise ValueError(f"no turn/start prompt found in {source}")
        stage = from_phase if from_phase in STAGE_ORDER else "prd"
        updates = {
            k: v
            for k, v in (("provider", provider), ("model", model), ("llm_audit", llm_audit))
            if v is not None
        }
        if updates:
            self.settings = replace(self.settings, **updates)
        await self.aclose_sessions()
        self._new_run(prompt)
        ctx = self.ctx
        idx = STAGE_ORDER.index(stage)
        for prior in STAGE_ORDER[:idx]:
            fname = _ARTIFACT_FILES.get(prior, f"{prior}.md")
            src = source / "artifacts" / fname
            if src.is_file():
                dst = ctx.run_dir / "artifacts" / fname
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                ctx.artifacts[prior] = dst.read_text(encoding="utf-8")
                self._audited_stages.add(prior)
        for sub in ("sources", "board"):
            if (source / sub).is_dir():
                shutil.copytree(source / sub, ctx.run_dir / sub, dirs_exist_ok=True)
        if stage in {"implementation", "qa"} and (source / "workdir").is_dir():
            shutil.copytree(
                source / "workdir",
                ctx.workdir,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
        for text in ctx.artifacts.values():
            ctx.known_sources.update(re.findall(r"https?://[^\s)\]\"'>|]+", text))
        fork_ev = self.events.append(
            "fork",
            agent="orchestrator",
            data={"source_run": source.name, "from_phase": stage, "up_to_seq": up_to_seq, "message": message},
        )
        yield fork_ev
        resume_msg = (
            f"Forked from run {source.name} at stage '{stage}'. Earlier artifacts are already copied "
            f"({', '.join(ctx.artifacts) or 'none'}). Resume from '{stage}' onward."
            + (f"\nAdditional instruction: {message}" if message else "")
        )
        async for ev in self.send(resume_msg, auto_rerun=auto_rerun):
            yield ev

    async def run_friction(self) -> dict[str, Any]:
        if self.ctx is None:
            return {"run_id": self.run_id, "friction": [], "worked": [], "conclusion": "no active run"}
        result = await run_friction_audit(
            self.run_id,
            self.events.read(),
            memory=self.memory,
            session_factory=self.session_factory,
            settings=self.settings,
        )
        self.events.append("friction/audit", agent="orchestrator", data=result)
        return result

    async def steer(self, target: str, message: str) -> dict[str, Any]:
        if self.steerer is None:
            return {"ok": False, "error": "no active run"}
        return await self.steerer.steer(target, message)

    async def abort(self, target: str = "active") -> list[str]:
        return await self.steerer.abort(target) if self.steerer else []

    def get_artifacts(self) -> dict[str, str]:
        return dict(self.ctx.artifacts) if self.ctx else {}

    def list_workdir_files(self) -> list[str]:
        if self.ctx is None or not self.ctx.workdir.is_dir():
            return []
        return sorted(
            p.relative_to(self.ctx.workdir).as_posix()
            for p in self.ctx.workdir.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        )

    def get_metrics(self) -> dict[str, Any]:
        return derive_metrics(self.events.read()) if self.events else {}

    def get_tracebacks(self) -> list[dict[str, Any]]:
        if self.events is None:
            return []
        return [e["data"] for e in self.events.read() if e.get("kind") == "exception"]

    def get_tasks(self) -> list[dict[str, Any]]:
        return derive_tasks(self.events.read()) if self.events else []

    def get_threads(self) -> dict[str, dict[str, Any]]:
        return derive_threads(self.events.read()) if self.events else {}

    def get_board(self) -> SharedBoard | None:
        return self.board

    async def aclose_sessions(self) -> None:
        if self.team is not None:
            await self.team.aclose_all()
        if self._orch_session is not None:
            try:
                await self._orch_session.aclose()
            except Exception:
                pass
            self._orch_session = None

    async def aclose(self) -> None:
        await self.aclose_sessions()
        self.close()

    def close(self) -> None:
        if self.events:
            self.events.close()
        if self._owns_memory:
            self.memory.close()

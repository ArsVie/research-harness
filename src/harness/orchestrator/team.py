"""Live expert threads: scoped Pi built-ins, native custom tools, fresh contexts, safe parallelism."""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import resolve_role_model, resolve_role_tool_budget
from ..experiments.runner import ExperimentRunner, SpikeSpec
from ..observability.errors import capture_exception
from ..phases.base import EXPERTS_BY_NAME, ExpertSpec, RunContext, verbatim_block
from ..research_tools.web import fetch_url, web_search
from ..runtime.protocol import AgentSession
from .board import SharedBoard
from .tasks import TaskTracker
from .tools import expert_exclude_tools, expert_extra_builtins, expert_tools, format_tool_output

MAX_EXPERT_TOOL_ROUNDS = 30
_ROLE_SCOPE: dict[str, str] = {
    "research": (
        "Scope: domain/environment research, design options and trade-offs, recommended architecture, "
        "open risks/spikes needed, and cited sources. Keep output at research/architecture level "
        "(leave API contracts and code to PRD/spec and implementation). "
        "Handoff: save your concise note via board(action='write', stage='planning', section='<name>')."
    ),
    "prd_spec": (
        "Scope: consolidate the PRD (user goals, scope, behaviors, acceptance criteria) and Technical Spec "
        "(file/module layout, data structures, interfaces/contracts, test & smoke plan); use run_spike to verify "
        "risky technical assumptions before locking the spec. "
        "Handoff: write PRD and Spec sections to the board or return them clearly in your reply "
        "(the orchestrator saves artifact/prd and artifact/spec)."
    ),
    "experiment": (
        "Scope: run focused empirical spikes via run_spike to test concrete hypotheses across inputs/configs. "
        "Handoff: report measured exit codes, timings, and stdout/conclusion with exp:<id> on the board or in your reply."
    ),
    "implementation": (
        "Scope: write production code and automated tests in workdir matching ../artifacts/prd.md and ../artifacts/spec.md "
        "using read, ls, find, grep, edit, and write. Batch multiple edits to the same file into one edit call. "
        "Handoff: return a brief summary of files written and the SMOKE_CMD to verify them."
    ),
    "qa": (
        "Scope: verify the built workdir end-to-end against ../artifacts/prd.md and ../artifacts/spec.md "
        "by running real test/smoke/interaction commands via bash/powershell. Use read/grep for file inspection "
        "and combine independent shell checks into fewer bash commands. "
        "Handoff: report observed commands, exit codes, outputs, and any concrete defects in your reply "
        "(the orchestrator saves artifact/qa)."
    ),
}
__all__ = ["ExpertThread", "TeamManager", "MAX_EXPERT_TOOL_ROUNDS"]


@dataclass
class ExpertThread:
    name: str
    role: str
    state: str = "running"
    session: AgentSession | None = None
    owned_files: tuple[str, ...] = ()
    task_id: str = ""
    tier: str = "balanced"
    turns: int = 0
    last_output: str = ""
    errors: list[dict[str, Any]] = field(default_factory=list)
    _turn_aid: str | None = None
    _turn_written: list[str] = field(default_factory=list)
    _turn_rejected: list[str] = field(default_factory=list)
    _turn_calls: int = 0
    _turn_t0: float = 0.0


class TeamManager:
    def __init__(self, ctx: RunContext, board: SharedBoard, tasks: TaskTracker) -> None:
        self.ctx = ctx
        self.board = board
        self.tasks = tasks
        self.threads: dict[str, ExpertThread] = {}
        self._prd_lock = asyncio.Lock()

    def _emit_thread(self, th: ExpertThread, parent_id: str | None = None) -> dict[str, Any]:
        return self.ctx.events.append(
            "thread/state",
            phase=th.role,
            agent=th.name,
            data={
                "name": th.name,
                "role": th.role,
                "state": th.state,
                "owned_files": list(th.owned_files),
                "task_id": th.task_id,
                "tier": th.tier,
                "turns": th.turns,
            },
            parent_id=parent_id,
        )

    @staticmethod
    def _norm_files(files: list[str] | None) -> tuple[str, ...]:
        out: list[str] = []
        for raw in files or ():
            text = str(raw).strip().lstrip("@")
            path = Path(text)
            if not text or path.is_absolute() or ".." in path.parts:
                continue
            rel = path.as_posix().lstrip("./")
            if rel and rel not in out:
                out.append(rel)
        return tuple(out)

    def _workspace_state(self) -> str:
        wfiles = (
            sorted(
                p.relative_to(self.ctx.workdir).as_posix()
                for p in self.ctx.workdir.rglob("*")
                if p.is_file() and "__pycache__" not in p.parts
            )
            if self.ctx.workdir.is_dir()
            else []
        )
        w_desc = ", ".join(wfiles[:12]) + (f" (+{len(wfiles) - 12} more)" if len(wfiles) > 12 else "") if wfiles else "empty"
        art_desc = ", ".join(sorted(self.ctx.artifacts)) or "none"
        board_secs = [f"{s['stage']}/{s['section']}" for s in self.board.list_sections()]
        b_desc = ", ".join(board_secs[:12]) or "empty"
        return f"Workspace state: workdir={w_desc}; artifacts={art_desc}; board={b_desc}."

    @staticmethod
    def _expert_system(
        spec: ExpertSpec, name: str, owned_files: tuple[str, ...], workspace_state: str = ""
    ) -> str:
        lines = [
            f"You are {name} ({spec.name} expert). {spec.role_summary}",
            "Ground every claim in a real source, tool result, or file.",
            "Your cwd is the run's workdir. Saved stage artifacts live in ../artifacts/ "
            "(plan.md, prd.md, spec.md, implementation.md, qa.md); read shared board notes via board(action='read') or ../board/.",
        ]
        if workspace_state:
            lines.append(workspace_state)
        if scope := _ROLE_SCOPE.get(spec.name):
            lines.append(scope)
        if owned_files:
            lines.append(f"Owned files: {', '.join(owned_files)}.")
        return "\n".join(lines)

    async def _run_expert_tool(
        self, th: ExpertThread, tool: str, args: dict[str, Any], parent_id: str | None
    ) -> Any:
        try:
            if tool == "tasks":
                action = str(args.get("action") or "list").strip().lower()
                if action == "create":
                    return self.tasks.create(
                        str(args.get("title", "")),
                        stage=str(args.get("stage", th.role)),
                        owner=str(args.get("owner", th.name)),
                        depends_on=args.get("depends_on"),
                        artifact=str(args.get("artifact", "")),
                        task_id=str(args.get("task_id", "")),
                        parent_id=parent_id,
                    )
                if action == "update":
                    return self.tasks.update(
                        str(args["task_id"]),
                        status=args.get("status") or None,
                        owner=args.get("owner") or None,
                        notes=str(args.get("notes", "")),
                        artifact=args.get("artifact") or None,
                        increment_attempt=bool(args.get("increment_attempt", False)),
                        parent_id=parent_id,
                    )
                return self.tasks.list(stage=args.get("stage") or None, status=args.get("status") or None)
            if tool == "board":
                action = str(args.get("action") or "read").strip().lower()
                if action == "write":
                    return str(
                        self.board.write(
                            str(args.get("stage", th.role)),
                            str(args.get("section", th.name)),
                            str(args.get("content", "")),
                            agent=th.name,
                            parent_id=parent_id,
                        )
                    )
                return self.board.read(args.get("stage") or None, args.get("section") or None)
            if tool == "web":
                if not self.ctx.settings.enable_web_search:
                    return {"ok": False, "error": "web search is disabled in settings"}
                if url := str(args.get("url") or "").strip():
                    result = await fetch_url(
                        url,
                        max_chars=4000,
                        timeout=self.ctx.settings.web_timeout_s,
                        save_dir=self.ctx.run_dir / "sources",
                        index=len(self.ctx.known_sources),
                    )
                    final_url = str(result.get("url") or url)
                    self.ctx.known_sources.add(final_url)
                    self.ctx.known_sources.add(url)
                    excerpt = (
                        f"## Fetched source: {result.get('title', '')} <{final_url}>\n"
                        f"{str(result.get('text', ''))[:3000]}"
                    )
                    self.ctx.source_excerpts[final_url] = excerpt
                    self.ctx.source_excerpts[url] = excerpt
                    self.ctx.evidence_block += f"\n\n{excerpt}"
                    return result
                query = str(args.get("query") or "").strip()
                hits = await web_search(
                    query,
                    max_results=int(args.get("max_results", 5)),
                    timeout=self.ctx.settings.web_timeout_s,
                )
                for hit in hits:
                    if hit_url := str(hit.get("url") or "").strip():
                        self.ctx.known_sources.add(hit_url)
                        self.ctx.source_excerpts.setdefault(
                            hit_url,
                            f"## Search hit: {hit.get('title', '')} <{hit_url}>\n{str(hit.get('snippet', ''))[:500]}",
                        )
                summary = "\n".join(
                    f"- {hit.get('title', '')} <{hit.get('url', '')}> {hit.get('snippet', '')[:300]}"
                    for hit in hits
                )
                self.ctx.evidence_block += f"\n\n## Web search: {query}\n{summary}"
                return hits
            if tool == "run_spike":
                raw_id = str(args.get("id") or f"spike-{len(self.ctx.spike_summaries) + 1}").strip()
                spike_id = (
                    re.sub(r"^(?:exp:)+", "", raw_id, flags=re.I)
                    or f"spike-{len(self.ctx.spike_summaries) + 1}"
                )
                spec = SpikeSpec(
                    id=spike_id,
                    hypothesis=str(args.get("hypothesis", "")),
                    code=str(args.get("code", "")),
                    inputs=dict(args.get("inputs") or {}),
                    configs=list(args.get("configs") or [{}]),
                    timeout_s=float(args.get("timeout_s", self.ctx.settings.spike_timeout_s)),
                )
                runner = ExperimentRunner(self.ctx.run_dir, self.ctx.events, self.ctx.memory)
                outcomes = await runner.run_spike(spec)
                self.ctx.known_sources.add(f"exp:{spec.id}")
                brief = [
                    f"## exp:{spec.id} — {spec.hypothesis}",
                    *(
                        f"- `{json.dumps(o.config, sort_keys=True)}` exit {o.exit_code} "
                        f"({o.elapsed_ms:.0f}ms): "
                        f"{' '.join((o.stdout or o.stderr).split())[:300]}"
                        for o in outcomes
                    ),
                ]
                self.ctx.spike_summaries.append("\n".join(brief))
                return [o.__dict__ for o in outcomes]
            if tool in {"write", "edit"}:
                raw_path = str(args.get("path") or "").strip()
                rel = self._norm_files([raw_path])
                if not rel:
                    th._turn_rejected.append(raw_path)
                    return {"ok": False, "error": f"path escapes workdir: {raw_path}"}
                target = rel[0]
                if th.owned_files and target not in th.owned_files:
                    th._turn_rejected.append(target)
                    return {
                        "ok": False,
                        "error": f"path '{target}' is outside owned_files ({list(th.owned_files)})",
                    }
                dest = self.ctx.workdir / target
                dest.parent.mkdir(parents=True, exist_ok=True)
                if tool == "edit" and dest.is_file():
                    cur = dest.read_text(encoding="utf-8")
                    if isinstance(args.get("edits"), list):
                        body = cur
                        for ed in args["edits"]:
                            if isinstance(ed, dict) and "oldText" in ed:
                                body = body.replace(str(ed["oldText"]), str(ed.get("newText", "")), 1)
                    elif "oldText" in args:
                        body = cur.replace(str(args["oldText"]), str(args.get("newText", "")), 1)
                    elif "content" in args:
                        body = str(args["content"]).rstrip("\n") + "\n"
                    else:
                        return {"ok": False, "error": "edit requires oldText/newText or edits list"}
                else:
                    body = str(args.get("content", "")).rstrip("\n") + "\n"
                dest.write_text(body, encoding="utf-8")
                if target not in th._turn_written:
                    th._turn_written.append(target)
                return {"ok": True, "path": target, "bytes": len(body)}
            return {"ok": False, "error": f"unknown expert tool: {tool}"}
        except Exception as exc:
            err = capture_exception(exc, agent=th.name, phase=th.role, cause_event_id=parent_id)
            self.ctx.events.append("exception", phase=th.role, agent=th.name, data=err, parent_id=parent_id)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _make_handler(self, th: ExpertThread):
        async def handle(name: str, args: dict[str, Any]) -> Any:
            th._turn_calls += 1
            limit = resolve_role_tool_budget(self.ctx.settings, th.role)
            elapsed = time.monotonic() - th._turn_t0
            remaining = limit - th._turn_calls
            hint = " — wrap up and write your board note soon" if 0 <= remaining <= 3 else ""
            budget = f"tool call {th._turn_calls}/{limit}, {elapsed:.1f}s{hint}"
            is_board_write = name == "board" and str(args.get("action") or "").strip().lower() == "write"
            if th._turn_calls > limit + (1 if is_board_write else 0):
                return format_tool_output(
                    {"ok": False, "error": "tool budget reached; finalize your response now"},
                    budget=budget,
                )
            aid = th._turn_aid
            await self.ctx.hooks.run(
                "before_tool",
                {"ctx": self.ctx, "agent": th.name, "phase": th.role, "tool": name, "args": args},
            )
            self.ctx.events.append(
                "tool/call", phase=th.role, agent=th.name, data={"name": name, "args": args}, parent_id=aid
            )
            result = await self._run_expert_tool(th, name, args, aid)
            self.ctx.events.append(
                "tool/result", phase=th.role, agent=th.name, data={"name": name, "text": str(result)[:500]}, parent_id=aid
            )
            await self.ctx.hooks.run(
                "after_tool",
                {"ctx": self.ctx, "agent": th.name, "phase": th.role, "tool": name, "result": result},
            )
            return format_tool_output(result, budget=budget)

        return handle

    async def _run_turn(
        self, th: ExpertThread, prompt: str, *, parent_id: str | None
    ) -> dict[str, Any]:
        session = th.session
        if session is None:
            return {
                "ok": False,
                "name": th.name,
                "role": th.role,
                "error": f"thread {th.name} has no live session",
            }
        for steer in self.ctx.steerer.drain(th.name):
            prompt += f"\n\n## Steering Update\n{steer}"
        entry = {"ctx": self.ctx, "agent": th.name, "phase": th.role, "prompt": prompt}
        aid: str | None = None
        stats: dict[str, Any] = {}
        final_text = ""
        th._turn_written = []
        th._turn_rejected = []
        th._turn_calls = 0
        th._turn_t0 = time.monotonic()
        custom_names = {t["name"] for t in expert_tools(th.role)}
        pending_writes: list[str] = []
        try:
            await self.ctx.hooks.run("before_agent", entry)
            self.ctx.steerer.register(th.name, session)
            th.state = "running"
            self._emit_thread(th, parent_id)
            start_ev = self.ctx.events.append(
                "agent/start",
                phase=th.role,
                agent=th.name,
                data={"prompt": prompt, "tier": th.tier},
                parent_id=parent_id,
            )
            aid = start_ev["id"]
            th._turn_aid = aid

            chunks: list[str] = []
            async for delta in session.stream_send(prompt):
                if delta.kind == "text":
                    chunks.append(delta.text)
                    self.ctx.events.append(
                        "chunk", phase=th.role, agent=th.name, data={"text": delta.text}, parent_id=aid
                    )
                elif (
                    delta.kind == "tool_start"
                    and delta.name
                    and delta.name not in custom_names
                    and not (delta.args or {}).get("_handled")
                ):
                    await self.ctx.hooks.run(
                        "before_tool",
                        {"ctx": self.ctx, "agent": th.name, "phase": th.role, "tool": delta.name, "args": delta.args},
                    )
                    self.ctx.events.append(
                        "tool/call",
                        phase=th.role,
                        agent=th.name,
                        data={"name": delta.name, "args": delta.args},
                        parent_id=aid,
                    )
                    if delta.name in {"write", "edit"}:
                        raw = str((delta.args or {}).get("path") or "").strip().lstrip("@")
                        norm = self._norm_files([raw])
                        pending_writes.append(norm[0] if norm else raw)
                elif (
                    delta.kind == "tool_end"
                    and delta.name
                    and delta.name not in custom_names
                    and not (delta.args or {}).get("_handled")
                ):
                    self.ctx.events.append(
                        "tool/result",
                        phase=th.role,
                        agent=th.name,
                        data={"name": delta.name, "text": delta.text[:500]},
                        parent_id=aid,
                    )
                    await self.ctx.hooks.run(
                        "after_tool",
                        {"ctx": self.ctx, "agent": th.name, "phase": th.role, "tool": delta.name, "result": delta.text},
                    )
                    if delta.name in {"write", "edit"} and pending_writes:
                        path = pending_writes.pop(0)
                        if (delta.args or {}).get("isError"):
                            if path and path not in th._turn_rejected:
                                th._turn_rejected.append(path)
                        elif path and path not in th._turn_written:
                            th._turn_written.append(path)
            th.turns += 1
            reply = session.last_reply
            final_text = reply.text if reply and reply.text else "".join(chunks)
            stats = await session.stats()
            self.ctx.wire.save(
                th.name,
                th.role,
                prompt,
                {
                    "text": final_text,
                    "stats": stats,
                    "tool_calls": reply.tool_calls if reply else [],
                },
            )
            if th.state != "killed":
                th.state = "waiting"
            th.last_output = final_text
            self._emit_thread(th, parent_id)
            self.ctx.events.append(
                "agent/end",
                phase=th.role,
                agent=th.name,
                data={"stats": stats, "chars": len(final_text)},
                parent_id=aid,
            )
            await self.ctx.hooks.run("after_agent", {**entry, "stats": stats, "response": final_text})
            self.ctx.steerer.unregister(th.name)
            return {
                "ok": True,
                "name": th.name,
                "role": th.role,
                "state": th.state,
                "tier": th.tier,
                "output": th.last_output,
                "files_written": list(th._turn_written),
                "files_rejected": list(th._turn_rejected),
            }
        except Exception as exc:
            err = capture_exception(exc, agent=th.name, phase=th.role, cause_event_id=aid)
            th.errors.append(err)
            self.ctx.events.append(
                "exception", phase=th.role, agent=th.name, data=err, parent_id=aid
            )
            await self.ctx.hooks.run("on_error", {**entry, "error": err})
            th.state = "failed"
            self._emit_thread(th, parent_id)
            self.ctx.steerer.unregister(th.name)
            return {
                "ok": False,
                "name": th.name,
                "role": th.role,
                "error": str(exc),
                "traceback": err["traceback"],
            }

    async def spawn(
        self,
        role: str,
        name: str,
        brief: str,
        *,
        task_id: str = "",
        owned_files: list[str] | None = None,
        tier: str | None = None,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        spec = EXPERTS_BY_NAME.get(role)
        if spec is None:
            return {"ok": False, "error": f"unknown role: {role}"}
        name = (name or "").strip() or f"{role}-{len(self.threads) + 1}"
        if not spec.parallel_allowed and any(
            t.role == role and t.name != name and t.state in {"running", "waiting"}
            for t in self.threads.values()
        ):
            return {"ok": False, "error": f"{role} is single-agent; concurrent spawn blocked"}
        if role == "prd_spec" and self._prd_lock.locked():
            return {"ok": False, "error": "prd_spec is single-agent; concurrent spawn blocked"}

        norm_owned = self._norm_files(owned_files)
        active_impl = [
            t for t in self.threads.values()
            if t.role == "implementation" and t.name != name and t.state == "running"
        ]
        if role == "implementation" and active_impl:
            if not norm_owned or any(
                not t.owned_files or (set(norm_owned) & set(t.owned_files))
                for t in active_impl
            ):
                return {
                    "ok": False,
                    "error": "parallel implementation workers must declare disjoint owned_files",
                }

        chosen_tier, model = resolve_role_model(self.ctx.settings, role, tier)
        old = self.threads.get(name)
        th = ExpertThread(
            name=name,
            role=role,
            state="running",
            owned_files=norm_owned,
            task_id=task_id,
            tier=chosen_tier,
        )
        self.threads[name] = th

        if old is not None and old.state != "killed" and old.session is not None:
            try:
                await old.session.abort()
            except Exception:
                pass
            try:
                await old.session.aclose()
            except Exception:
                pass

        read_roots = tuple(dict.fromkeys((self.ctx.workdir, self.ctx.run_dir, *self.ctx.envelope.roots)))
        th.session = self.ctx.session_factory(
            self.ctx.settings,
            role=role,
            system_prompt=self._expert_system(spec, name, norm_owned, self._workspace_state()),
            model=model,
            cwd=self.ctx.workdir,
            read_only=spec.read_only,
            no_tools=spec.no_tools,
            tools=expert_tools(role),
            tool_handler=self._make_handler(th),
            exclude_tools=expert_exclude_tools(role),
            extra_builtins=expert_extra_builtins(role),
            owned_files=norm_owned,
            read_roots=read_roots,
            max_tool_calls=resolve_role_tool_budget(self.ctx.settings, role),
        )
        if task_id:
            try:
                self.tasks.update(task_id, status="in_progress", owner=name, parent_id=parent_id)
            except KeyError:
                pass

        prompt = f"{verbatim_block(self.ctx.envelope, role)}\n\n{brief}"
        if role == "prd_spec":
            async with self._prd_lock:
                return await self._run_turn(th, prompt, parent_id=parent_id)
        return await self._run_turn(th, prompt, parent_id=parent_id)

    async def spawn_many(
        self, calls: list[dict[str, Any]], *, parent_id: str | None = None
    ) -> list[dict[str, Any]]:
        return list(
            await asyncio.gather(
                *(
                    self.spawn(
                        str(call.get("role", "")),
                        str(call.get("name", "")),
                        str(call.get("brief", "")),
                        task_id=str(call.get("task_id", "")),
                        owned_files=call.get("owned_files"),
                        tier=call.get("tier"),
                        parent_id=parent_id,
                    )
                    for call in calls
                )
            )
        )

    async def message(
        self, name: str, prompt: str, *, parent_id: str | None = None
    ) -> dict[str, Any]:
        th = self.threads.get(name)
        if th is None:
            return {"ok": False, "error": f"unknown thread: {name}"}
        if th.state == "killed" or th.session is None:
            return {
                "ok": False,
                "error": f"thread {name} is {th.state}; spawn a fresh expert instead",
            }
        if th.state == "running":
            return await self.ctx.steerer.steer(name, prompt)
        return await self._run_turn(th, prompt, parent_id=parent_id)

    async def kill(self, name: str, *, parent_id: str | None = None) -> dict[str, Any]:
        th = self.threads.get(name)
        if th is None:
            return {"ok": False, "error": f"unknown thread: {name}"}
        if th.session is not None:
            try:
                await th.session.abort()
            except Exception:
                pass
            try:
                await th.session.aclose()
            except Exception:
                pass
            th.session = None
        self.ctx.steerer.unregister(name)
        th.state = "killed"
        self._emit_thread(th, parent_id)
        return {"ok": True, "name": name, "state": "killed"}

    def status(self) -> dict[str, Any]:
        return {
            "threads": {
                name: {
                    "role": th.role,
                    "state": th.state,
                    "owned_files": list(th.owned_files),
                    "task_id": th.task_id,
                    "tier": th.tier,
                    "turns": th.turns,
                    "errors": len(th.errors),
                }
                for name, th in self.threads.items()
            },
            "tasks": self.tasks.list(),
            "board": self.board.list_sections(),
        }

    async def aclose_all(self) -> None:
        for th in self.threads.values():
            session = th.session
            if session is None:
                continue
            try:
                if th.state == "running":
                    await session.abort()
                await session.aclose()
            except Exception:
                pass
            finally:
                th.session = None
                self.ctx.steerer.unregister(th.name)

from __future__ import annotations

import asyncio
import inspect
import json
from collections import deque
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from ..config import Settings, resolve_model_spec
from .pi_rpc import PiRPCSession
from .protocol import AgentSession, Delta, Reply, ToolCall, ToolHandler, ToolSpec

Responder = Callable[[str, list[str], str], Any]
SessionFactory = Callable[..., AgentSession]
_CHUNK = 24
_MAX_FAKE_ROUNDS = 40


def _format_results(results: list[tuple[str, Any]]) -> str:
    parts = [
        f"### {name}\n{res if isinstance(res, str) else json.dumps(res, ensure_ascii=False, indent=2, default=str)}"
        for name, res in results
    ]
    return "## Tool Results\n" + "\n".join(parts)


class FakeSession:
    """Deterministic scripted session with native parallel ToolCall execution."""

    def __init__(
        self,
        responder: Responder | None = None,
        *,
        role: str = "",
        delay: float = 0.0,
        tools: list[ToolSpec] | None = None,
        tool_handler: ToolHandler | None = None,
    ) -> None:
        self.responder: Responder = responder or (lambda prompt, steers, role: f"[{role}] {prompt}")
        self.role = role
        self.delay = delay
        self.tools = list(tools or ())
        self.tool_handler = tool_handler
        self.prompts: list[str] = []
        self.steers: list[str] = []
        self.aborted = False
        self.turns = 0
        self.last_reply: Reply | None = None

    async def stream_send(self, prompt: str) -> AsyncIterator[Delta]:
        self.aborted = False
        self.turns += 1
        cur_prompt = prompt
        deltas: list[Delta] = []
        executed: list[dict[str, Any]] = []
        final_text = ""

        for _ in range(_MAX_FAKE_ROUNDS):
            self.prompts.append(cur_prompt)
            script = self.responder(cur_prompt, self.steers, self.role)
            if inspect.isawaitable(script):
                script = await script

            prose = ""
            calls: list[ToolCall] = []
            if isinstance(script, ToolCall):
                calls = [script]
            elif isinstance(script, list) and all(isinstance(c, ToolCall) for c in script):
                calls = list(script)
            elif (
                isinstance(script, tuple)
                and len(script) == 2
                and isinstance(script[0], str)
                and isinstance(script[1], list)
                and all(isinstance(c, ToolCall) for c in script[1])
            ):
                prose, calls = script[0], list(script[1])
            elif isinstance(script, str):
                prose = script
            else:
                step_parts: list[str] = []
                async for delta in script:
                    if self.aborted:
                        break
                    if self.delay:
                        await asyncio.sleep(self.delay)
                    deltas.append(delta)
                    if delta.kind == "text":
                        step_parts.append(delta.text)
                    yield delta
                final_text = "".join(step_parts)
                break

            if prose:
                async for delta in self._text_deltas(prose):
                    if self.aborted:
                        break
                    if self.delay:
                        await asyncio.sleep(self.delay)
                    deltas.append(delta)
                    yield delta
                final_text = prose

            if not calls or self.tool_handler is None or self.aborted:
                break

            for c in calls:
                d_start = Delta("tool_start", name=c.name, args={**c.args, "_handled": True}, agent=self.role)
                deltas.append(d_start)
                yield d_start
                executed.append({"name": c.name, "args": dict(c.args)})

            outputs = await asyncio.gather(
                *(self.tool_handler(c.name, dict(c.args)) for c in calls)
            )
            results: list[tuple[str, Any]] = []
            for c, out in zip(calls, outputs):
                text_out = out if isinstance(out, str) else json.dumps(out, default=str)
                d_end = Delta("tool_end", name=c.name, args={**c.args, "_handled": True}, text=text_out, agent=self.role)
                deltas.append(d_end)
                yield d_end
                results.append((c.name, out))
            cur_prompt = _format_results(results)

        self.last_reply = Reply(
            text=final_text or "".join(d.text for d in deltas if d.kind == "text"),
            deltas=deltas,
            stats=await self.stats(),
            tool_calls=executed,
        )

    def _text_deltas(self, text: str) -> AsyncIterator[Delta]:
        async def stream() -> AsyncIterator[Delta]:
            for i in range(0, len(text), _CHUNK):
                yield Delta("text", text=text[i : i + _CHUNK], agent=self.role)
        return stream()

    async def steer(self, message: str) -> None:
        self.steers.append(message)

    async def abort(self) -> None:
        self.aborted = True

    async def stats(self) -> dict[str, object]:
        return {"provider": "fake", "turns": self.turns, "role": self.role}

    async def aclose(self) -> None:
        return None


_REPLAY_SKIP_BUILTINS = frozenset({"read", "ls", "find", "grep", "bash", "powershell"})


class ReplaySession:
    """Replays recorded wire dumps (including native tool calls) turn-by-turn."""

    def __init__(
        self,
        source: str | Callable[[], tuple[str, dict[str, Any] | None, list[dict[str, Any]]]],
        *,
        role: str = "",
        stats: dict[str, Any] | None = None,
        tool_handler: ToolHandler | None = None,
    ) -> None:
        self._source = source
        self.text = source if isinstance(source, str) else ""
        self.role = role
        self.tool_handler = tool_handler
        self.recorded = {**(stats or {}), "provider": "replay"}
        self.aborted = False
        self.last_reply: Reply | None = None

    async def stream_send(self, prompt: str) -> AsyncIterator[Delta]:
        self.aborted = False
        tool_calls: list[dict[str, Any]] = []
        if callable(self._source):
            text, stats, tool_calls = self._source()
            self.text = text
            self.recorded = {**(stats or {}), "provider": "replay"}
        else:
            text = self._source
        deltas: list[Delta] = []
        if tool_calls and self.tool_handler is not None:
            for call in tool_calls:
                if self.aborted:
                    break
                name = str(call.get("name") or "")
                args = dict(call.get("args") or {})
                d_start = Delta("tool_start", name=name, args={**args, "_handled": True}, agent=self.role)
                deltas.append(d_start)
                yield d_start
                if self.role != "orchestrator" and name in _REPLAY_SKIP_BUILTINS:
                    out: Any = {"ok": True, "replayed": True}
                else:
                    out = await self.tool_handler(name, args)
                d_end = Delta(
                    "tool_end",
                    name=name,
                    args={**args, "_handled": True},
                    text=out if isinstance(out, str) else json.dumps(out, default=str),
                    agent=self.role,
                )
                deltas.append(d_end)
                yield d_end
        for i in range(0, len(text), _CHUNK):
            if self.aborted:
                break
            delta = Delta("text", text=text[i : i + _CHUNK], agent=self.role)
            deltas.append(delta)
            yield delta
        self.last_reply = Reply(
            text="".join(d.text for d in deltas if d.kind == "text"),
            deltas=deltas,
            stats=await self.stats(),
            tool_calls=tool_calls,
        )

    async def steer(self, message: str) -> None:
        return None

    async def abort(self) -> None:
        self.aborted = True

    async def stats(self) -> dict[str, Any]:
        return dict(self.recorded)

    async def aclose(self) -> None:
        return None


def make_replay_factory(run_dir: Path) -> SessionFactory:
    """Session factory that serves the wire dumps recorded under `run_dir`."""
    wire_dir = Path(run_dir) / "wire"
    index = wire_dir / "index.jsonl"
    entries = [json.loads(line) for line in index.read_text(encoding="utf-8").splitlines() if line.strip()]
    by_key: dict[str, deque[dict[str, Any]]] = {}
    for entry in entries:
        agent = str(entry.get("agent") or "")
        phase = str(entry.get("phase") or "")
        if agent:
            by_key.setdefault(agent, deque()).append(entry)
        if phase and phase != agent:
            by_key.setdefault(phase, deque()).append(entry)
    overall: deque[dict[str, Any]] = deque(entries)
    used: set[str] = set()

    def next_payload(role: str) -> tuple[str, dict[str, Any] | None, list[dict[str, Any]]]:
        queue = by_key.get(role)
        while queue and queue[0]["file"] in used:
            queue.popleft()
        if queue:
            entry = queue.popleft()
        else:
            while overall and overall[0]["file"] in used:
                overall.popleft()
            if not overall:
                return ("", None, [])
            entry = overall.popleft()
        used.add(entry["file"])
        response = json.loads((wire_dir / entry["file"]).read_text(encoding="utf-8")).get("response")
        if isinstance(response, dict):
            return (
                str(response.get("text") or ""),
                response.get("stats"),
                list(response.get("tool_calls") or ()),
            )
        return str(response or ""), None, []

    def factory(
        settings: Settings,
        *,
        role: str = "",
        tool_handler: ToolHandler | None = None,
        **_: Any,
    ) -> AgentSession:
        return ReplaySession(lambda: next_payload(role), role=role, tool_handler=tool_handler)

    return factory


def make_session(
    settings: Settings,
    *,
    role: str = "",
    system_prompt: str = "",
    model: str | None = None,
    cwd: Path | None = None,
    read_only: bool = False,
    no_tools: bool = False,
    tier: str | None = None,
    thinking_effort: str | None = None,
    tools: list[ToolSpec] | None = None,
    tool_handler: ToolHandler | None = None,
    exclude_tools: tuple[str, ...] = (),
    extra_builtins: tuple[str, ...] = (),
    owned_files: tuple[str, ...] = (),
    read_roots: tuple[Path, ...] = (),
    max_tool_calls: int = 0,
) -> AgentSession:
    spec = resolve_model_spec(
        settings, tier=tier, role=role, model=model, effort=thinking_effort
    )
    if spec.provider == "fake":
        return FakeSession(role=role, tools=tools, tool_handler=tool_handler)
    return PiRPCSession(
        settings,
        model=spec.pi_target,
        system_prompt=system_prompt,
        cwd=cwd,
        read_only=read_only,
        no_tools=no_tools,
        role=role,
        spec=spec,
        tools=tools,
        tool_handler=tool_handler,
        exclude_tools=exclude_tools,
        extra_builtins=extra_builtins,
        owned_files=owned_files,
        read_roots=read_roots,
        max_tool_calls=max_tool_calls,
    )


__all__ = [
    "AgentSession",
    "Delta",
    "FakeSession",
    "PiRPCSession",
    "ReplaySession",
    "Reply",
    "SessionFactory",
    "ToolCall",
    "ToolHandler",
    "ToolSpec",
    "make_replay_factory",
    "make_session",
]

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

DeltaKind = Literal["text", "thinking", "tool_start", "tool_end", "status"]
ToolSpec = dict[str, Any]
ToolHandler = Callable[[str, dict[str, Any]], Awaitable[Any]]


@dataclass
class ToolCall:
    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass
class Delta:
    kind: DeltaKind
    text: str = ""
    name: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    agent: str = ""


@dataclass
class Reply:
    text: str = ""
    deltas: list[Delta] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)


class AgentSession(Protocol):
    """Unified live agent session (Pi RPC with native tools, replay, or scripted fake)."""

    last_reply: Reply | None

    def stream_send(self, prompt: str) -> AsyncIterator[Delta]: ...
    async def steer(self, message: str) -> None: ...
    async def abort(self) -> None: ...
    async def stats(self) -> dict[str, Any]: ...
    async def aclose(self) -> None: ...

"""Live steering: immediate delivery to active sessions, safe-boundary queues otherwise."""

from __future__ import annotations

from collections import deque
from typing import Any

from ..observability.events import EventLog
from ..runtime.protocol import AgentSession


class SteeringHub:
    def __init__(self, events: EventLog) -> None:
        self.events = events
        self._sessions: dict[str, AgentSession] = {}
        self._queues: dict[str, deque[str]] = {}
        self._order: list[str] = []

    def register(self, agent: str, session: AgentSession) -> None:
        self._sessions[agent] = session
        if agent in self._order:
            self._order.remove(agent)
        self._order.append(agent)

    def unregister(self, agent: str) -> None:
        self._sessions.pop(agent, None)
        if agent in self._order:
            self._order.remove(agent)

    def active_targets(self) -> list[str]:
        return list(self._sessions)

    def _resolve(self, target: str) -> str:
        if target != "active":
            return target
        return self._order[-1] if self._order else "orchestrator"

    async def steer(self, target: str, message: str) -> dict[str, Any]:
        target = self._resolve(target)
        session = self._sessions.get(target)
        delivered = "live" if session else "queued"
        if session:
            await session.steer(message)
        else:
            self._queues.setdefault(target, deque()).append(message)
        self.events.append(
            "steer",
            agent=target,
            data={"target": target, "message": message, "delivered": delivered},
        )
        return {"ok": True, "target": target, "delivered": delivered}

    def drain(self, target: str) -> list[str]:
        return list(self._queues.pop(target, ()))

    async def abort(self, target: str = "active") -> list[str]:
        if target == "active":
            targets = list(self._sessions)
        else:
            target = self._resolve(target)
            targets = [target] if target in self._sessions else []
        for name in targets:
            await self._sessions[name].abort()
        return targets

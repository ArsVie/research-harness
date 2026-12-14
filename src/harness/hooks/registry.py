"""Minimal lifecycle hook registry."""

from __future__ import annotations

import inspect
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

HOOK_POINTS: tuple[str, ...] = (
    "before_agent",
    "after_agent",
    "before_tool",
    "after_tool",
    "on_audit",
    "on_error",
)

HookFn = Callable[[dict[str, Any]], Any]


@dataclass(frozen=True)
class Hook:
    name: str
    point: str
    fn: HookFn
    priority: int = 50
    fail_closed: bool = False


class HookRegistry:
    def __init__(self) -> None:
        self._hooks: dict[str, list[Hook]] = {point: [] for point in HOOK_POINTS}

    def register(
        self,
        point: str,
        fn: HookFn,
        *,
        name: str = "",
        priority: int = 50,
        fail_closed: bool = False,
    ) -> Hook:
        hook = Hook(name or getattr(fn, "__name__", repr(fn)), point, fn, priority, fail_closed)
        self._hooks[point].append(hook)
        self._hooks[point].sort(key=lambda h: (h.priority, h.name))
        return hook

    def hooks(self, point: str) -> list[Hook]:
        return list(self._hooks[point])

    async def run(self, point: str, ctx: dict[str, Any]) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for hook in self._hooks[point]:
            try:
                result = hook.fn(ctx)
                if inspect.isawaitable(result):
                    await result
                records.append({"hook": hook.name, "ok": True, "error": "", "traceback": ""})
            except Exception as exc:
                record = {"hook": hook.name, "ok": False, "error": repr(exc), "traceback": traceback.format_exc()}
                records.append(record)
                ctx.setdefault("hook_errors", []).append(record)
                if hook.fail_closed:
                    raise
        return records

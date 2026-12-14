"""Harness exceptions and traceback capture."""

from __future__ import annotations

import traceback
from typing import Any


class HarnessError(Exception):
    """Base error carrying agent/phase provenance for the event ledger."""

    def __init__(
        self,
        message: str = "",
        *,
        agent: str = "",
        phase: str = "",
        code: str = "harness_error",
        retryable: bool = True,
        cause_event_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.agent = agent
        self.phase = phase
        self.code = code
        self.retryable = retryable
        self.cause_event_id = cause_event_id


class ExpertExecutionError(HarnessError):
    code = "expert_execution_error"


class AuditFailedError(HarnessError):
    code = "audit_failed"


class ToolError(HarnessError):
    code = "tool_error"


class AbortedError(HarnessError):
    code = "aborted"


def capture_exception(
    exc: BaseException,
    *,
    agent: str,
    phase: str,
    cause_event_id: str | None = None,
) -> dict[str, Any]:
    """Flatten an exception into an event-ready dict (full traceback, verbatim)."""
    retryable = getattr(exc, "retryable", True)
    return {
        "error_type": type(exc).__name__,
        "message": str(exc),
        "traceback": "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)
        ),
        "agent": agent,
        "phase": phase,
        "retryable": retryable,
        "cause_event_id": cause_event_id,
    }

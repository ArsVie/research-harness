"""Native JSON-Schema tool definitions and per-role Pi built-in tool scoping."""

from __future__ import annotations

import json
from typing import Any

from ..runtime.protocol import ToolSpec


def _prop(spec: Any) -> dict[str, Any]:
    if isinstance(spec, dict):
        return spec
    if isinstance(spec, tuple):
        return {"type": "string", "enum": list(spec)}
    if isinstance(spec, list):
        return {"type": "array", "items": {"type": spec[0]}}
    return {"type": spec}


def _tool(
    name: str,
    description: str,
    props: dict[str, Any],
    required: tuple[str, ...] = (),
) -> ToolSpec:
    params: dict[str, Any] = {
        "type": "object",
        "properties": {k: _prop(v) for k, v in props.items()},
    }
    if required:
        params["required"] = list(required)
    return {"name": name, "description": description, "parameters": params}


_STAGES = ("planning", "prd", "spec", "implementation", "qa")
_ROLES = ("research", "prd_spec", "experiment", "implementation", "qa")
_TIERS = ("fast", "balanced", "deep")
_TASK_STATUSES = ("pending", "in_progress", "blocked", "done", "failed", "stale")

_TASKS = _tool(
    "tasks",
    "Manage the shared task tracker: create, update, or list tasks.",
    {
        "action": ("create", "update", "list"),
        "title": "string",
        "stage": "string",
        "owner": "string",
        "depends_on": ["string"],
        "artifact": "string",
        "task_id": "string",
        "status": _TASK_STATUSES,
        "notes": "string",
        "increment_attempt": "boolean",
    },
    ("action",),
)

_BOARD = _tool(
    "board",
    "Read or write shared board markdown sections across the team.",
    {
        "action": ("read", "write"),
        "stage": "string",
        "section": "string",
        "content": "string",
    },
    ("action",),
)

_WEB = _tool(
    "web",
    "Search the web (pass query) or fetch a specific URL (pass url).",
    {"query": "string", "url": "string", "max_results": "integer"},
)

_RUN_SPIKE = _tool(
    "run_spike",
    "Run a reproducible Python experiment across 2+ configs reading JSON from HARNESS_INPUTS and HARNESS_CONFIG.",
    {
        "id": "string",
        "hypothesis": "string",
        "code": "string",
        "inputs": "object",
        "configs": ["object"],
        "timeout_s": "number",
    },
    ("id", "hypothesis", "code"),
)

ORCHESTRATOR_TOOLS: list[ToolSpec] = [
    _tool(
        "spawn_expert",
        "Spawn a fresh specialist expert thread. Emit multiple calls in one turn to run research scouts or disjoint-file implementers in parallel. Omit tier on normal spawns so the configured per-role default applies.",
        {
            "role": _ROLES,
            "name": "string",
            "brief": "string",
            "task_id": "string",
            "owned_files": ["string"],
            "tier": {
                "type": "string",
                "enum": list(_TIERS),
                "description": "Optional override. Omit on normal spawns to use the configured per-role default (e.g. research=fast, implementation=balanced, prd_spec=deep); only pass when escalating a retry.",
            },
        },
        ("role", "name", "brief"),
    ),
    _tool(
        "expert",
        "Control existing experts: steer a running expert or resume a waiting one (message), terminate a stuck thread (kill), or inspect threads/tasks/board (status).",
        {"action": ("message", "kill", "status"), "name": "string", "message": "string"},
        ("action",),
    ),
    _TASKS,
    _tool(
        "read",
        "Read an artifact (stage or filename), board note (board/<stage>[/<section>]), or workdir file. Omit path to list all available items.",
        {"path": "string"},
    ),
    _tool(
        "write",
        "Save a stage artifact (target='artifact/<stage>', prepending the verbatim user request) or a board section (target='board/<stage>/<section>').",
        {
            "target": "string",
            "content": "string",
            "from_expert": "string",
            "from_board": "string",
            "filename": "string",
        },
        ("target",),
    ),
    _tool(
        "audit_stage",
        "Run deterministic checks (0 tokens) followed by the independent read-only deep-tier Auditor on a stage.",
        {"stage": _STAGES},
        ("stage",),
    ),
    _tool(
        "run",
        "Run-level operations: save a snapshot, diff, rollback to a version, run a friction audit, or start a new run.",
        {
            "action": ("snapshot", "diff", "rollback", "friction", "new"),
            "reason": "string",
            "version": "string",
            "prompt": "string",
        },
        ("action",),
    ),
]

_ROLE_EXTRA_TOOLS: dict[str, tuple[ToolSpec, ...]] = {
    "research": (_WEB,),
    "prd_spec": (_WEB, _RUN_SPIKE),
    "experiment": (_RUN_SPIKE,),
    "implementation": (),
    "qa": (),
}

_ROLE_EXCLUDE_BUILTINS: dict[str, tuple[str, ...]] = {
    "research": ("edit", "write", "bash", "powershell"),
    "prd_spec": ("edit", "write", "bash", "powershell"),
    "experiment": ("edit", "write", "bash", "powershell"),
    "implementation": ("bash", "powershell"),
    "qa": ("edit", "write"),
}

_ROLE_EXTRA_BUILTINS: dict[str, tuple[str, ...]] = {
    "research": ("ls", "find", "grep"),
    "prd_spec": ("ls", "find", "grep"),
    "experiment": ("ls", "find", "grep"),
    "implementation": ("ls", "find", "grep"),
    "qa": ("ls", "find", "grep"),
}


def expert_tools(role: str) -> list[ToolSpec]:
    """Return the custom Harness JSON-schema tools for a role (paired with scoped Pi built-ins)."""
    return [_TASKS, _BOARD, *_ROLE_EXTRA_TOOLS.get(role, ())]


def expert_exclude_tools(role: str) -> tuple[str, ...]:
    """Return Pi built-in tools to exclude for a role (leaving its scoped built-ins active)."""
    return _ROLE_EXCLUDE_BUILTINS.get(role, ("edit", "write", "bash", "powershell"))


def expert_extra_builtins(role: str) -> tuple[str, ...]:
    """Return additional read-only Pi built-in tools to enable for a role."""
    return _ROLE_EXTRA_BUILTINS.get(role, ())


def format_tool_output(
    result: Any,
    *,
    budget: str = "",
    max_chars: int = 12000,
) -> str:
    """Serialize a tool result and attach the live step/round + elapsed-time signal."""
    body = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, indent=2, default=str)
    if len(body) > max_chars:
        body = body[:max_chars] + "\n... [truncated]"
    return f"{body}\n[{budget}]" if budget else body

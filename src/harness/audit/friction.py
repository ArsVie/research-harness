"""Optional end-of-pipeline friction & what-worked audit, condensed into memory."""

from __future__ import annotations

from typing import Any

from ..config import resolve_role_model

_SYSTEM = "You condense a pipeline ledger into exactly three bullets: friction points, then what worked."
_PROMPT = "Ledger summary:\n{summary}\n\nReply with exactly three short bullets."


async def run_friction_audit(
    run_id: str,
    events_list: list[dict[str, Any]],
    *,
    memory: Any,
    session_factory: Any = None,
    settings: Any = None,
) -> dict[str, Any]:
    friction: list[str] = []
    worked: list[str] = []
    durations: dict[str, float] = {}
    starts: dict[str, float] = {}
    failed: set[str] = set()

    for event in events_list:
        kind, phase = event.get("kind", ""), event.get("phase", "")
        data = event.get("data") or {}
        if kind == "phase/start":
            starts[phase] = event.get("ts", 0.0)
        elif kind == "phase/end" and phase in starts:
            durations[phase] = round((event.get("ts", 0.0) - starts[phase]) * 1000.0, 1)
        elif kind == "steer":
            friction.append(f"steer -> {event.get('agent', '')}: {str(data.get('message', ''))[:160]}")
        elif kind == "rerun":
            failed.add(str(data.get("from") or phase))
            friction.append(f"rerun from {data.get('from') or phase} (attempt {data.get('attempt', '?')})")
        elif kind == "exception":
            failed.add(phase)
            friction.append(f"exception in {phase}: {data.get('error_type', '')} {data.get('message', '')}"[:200])
        elif kind == "spike":
            worked.append(f"spike {data.get('spike_id', '')} exit {data.get('exit_code', 0)}")
        elif kind == "audit/verdict":
            if data.get("ok"):
                worked.append(f"audit passed: {phase}")
            else:
                failed.add(phase)
                friction.append(f"audit failed: {phase}: {'; '.join(data.get('violations', []))}"[:200])

    worked += [f"clean phase: {phase}" for phase in durations if phase not in failed]
    slowest = max(durations, key=durations.__getitem__) if durations else None
    summary = "\n".join([f"friction: {item}" for item in friction] + [f"worked: {item}" for item in worked])
    conclusion = "\n".join(f"- {item}" for item in (friction + worked)[:3]) or "- nothing notable"

    if session_factory and settings:
        _, model = resolve_role_model(settings, "friction")
        session = session_factory(
            settings,
            role="friction",
            system_prompt=_SYSTEM,
            model=model,
            read_only=True,
            no_tools=True,
        )
        try:
            reply = "".join(
                [delta.text async for delta in session.stream_send(_PROMPT.format(summary=summary)) if delta.kind == "text"]
            ).strip()
        finally:
            await session.aclose()
        conclusion = reply or conclusion

    memory.add("friction", run_id, f"Friction audit {run_id}", "\n".join(f"- {item}" for item in friction) or "- none")
    memory.add("conclusion", run_id, f"Conclusion {run_id}", conclusion)
    return {
        "run_id": run_id,
        "friction": friction,
        "worked": worked,
        "slowest_phase": slowest,
        "conclusion": conclusion,
    }

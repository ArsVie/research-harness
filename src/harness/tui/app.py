"""Streaming TUI: one conversation with the Orchestrator, plus 5 slash commands."""

from __future__ import annotations

import asyncio
import contextlib
import sys
import threading
from pathlib import Path
from typing import Any

from rich.console import Console

from ..config import Settings
from ..orchestrator.engine import StreamingOrchestrator

__all__ = ["run_tui", "run_once", "parse_command", "format_event"]

HELP = (
    "Type naturally to talk to the Orchestrator | /steer <expert> <msg> | /threads | "
    "/board [stage|file] | /abort | /quit"
)
_last_agent = ""


def parse_command(line: str) -> tuple[str, str, str]:
    """Parse one input line into (kind, arg, rest). Pure and side-effect free."""
    line = line.strip()
    if not line:
        return ("prompt", "", "")
    if not line.startswith("/"):
        return ("prompt", line, "")
    word, _, tail = line.partition(" ")
    cmd, tail = word[1:].lower(), tail.strip()
    if cmd == "steer":
        head, _, rest = tail.partition(" ")
        return ("steer", head, rest.strip())
    if cmd == "threads":
        return ("threads", "", "")
    if cmd == "board":
        return ("board", tail, "")
    if cmd == "abort":
        return ("abort", "", "")
    if cmd in {"quit", "exit"}:
        return ("quit", "", "")
    if cmd == "help":
        return ("help", "", "")
    return ("prompt", line, "")


def format_event(ev: dict[str, Any]) -> str | None:
    """Render one orchestrator event as a terminal line; None means silent."""
    global _last_agent
    kind, data, agent = ev.get("kind", ""), ev.get("data") or {}, ev.get("agent", "")
    if kind == "chunk":
        text = data.get("text", "")
        if not text:
            return None
        prefix = f"[{agent}] " if agent and agent != _last_agent else ""
        _last_agent = agent or _last_agent
        return prefix + text
    if kind == "phase/start":
        return f"\n▶ {ev.get('phase') or data.get('phase', '')}"
    if kind == "thread/state":
        files = ", ".join(str(f) for f in data.get("owned_files") or [])
        line = f"\n● {data.get('name', '')} ({data.get('role', '')}) → {data.get('state', '')}"
        return line + (f" files: {files}" if files else "")
    if kind == "task/create":
        return f"\n☐ {data.get('id', '')} [{data.get('stage', '')}] {data.get('title', '')}".rstrip()
    if kind == "task/update":
        line = f"\n☑ {data.get('id', '')} → {data.get('status', '')}".rstrip()
        return line + (f" — {data['notes']}" if data.get("notes") else "")
    if kind == "board/write":
        path = data.get("path") or f"board/{data.get('stage', '')}/{data.get('section', '')}.md"
        return f"\n📋 {path}"
    if kind == "stage/audit":
        mode = "det" if data.get("deterministic_ok") is False else "llm"
        verdict = "PASS" if data.get("ok") else "BLOCK"
        parts = [f"\n⚖ {data.get('stage', '')} [{mode}]: {verdict}"]
        if data.get("violations"):
            parts.append(f" violations: {'; '.join(str(v) for v in data['violations'])[:300]}")
        if data.get("warnings"):
            parts.append(f" warnings: {'; '.join(str(w) for w in data['warnings'])[:300]}")
        return "".join(parts)
    if kind == "tool/call":
        return f"\n> {data.get('agent') or agent}: {data.get('tool', data.get('name', ''))}"
    if kind == "artifact":
        return f"\n📄 {data.get('name') or data.get('path', 'artifact')}"
    if kind == "spike":
        return f"\n⚗ {data.get('spike_id', '')} {str(data.get('summary', ''))[:160]}".rstrip()
    if kind == "rerun/pending":
        stage = data.get("from") or data.get("rerun_from") or ev.get("phase", "")
        return f"\n⏸ {stage} blocked — reply to approve or redirect"
    if kind == "rerun":
        return f"\n↻ rerun from {data.get('from') or data.get('rerun_from') or ev.get('phase', '')}"
    if kind == "steer":
        return f"\n↪ steer {data.get('target', 'active')}: {data.get('message', '')}"
    if kind == "snapshot":
        return f"\n📸 snapshot {data.get('version', '')}".rstrip()
    if kind == "rollback":
        return f"\n⏪ rolled back to {data.get('version', '')}".rstrip()
    if kind == "fork":
        source = data.get("source_run") or data.get("source") or data.get("from") or ""
        return f"\n⑂ forked from {source}".rstrip()
    if kind == "exception":
        tail = "\n".join((data.get("traceback") or "").strip().splitlines()[-5:])
        return f"\n✖ {data.get('error_type', 'Error')}: {data.get('message', '')}\n{tail}"
    if kind == "friction/audit":
        return f"\n🧭 {data.get('conclusion') or data.get('summary') or str(data)[:300]}"
    if kind == "audit/verdict":
        violations = "; ".join(str(v) for v in data.get("violations") or [])[:300]
        warnings = "; ".join(str(w) for w in data.get("warnings") or [])[:300]
        line = f"\n⚖ ok={data.get('ok')} {violations}"
        return (line + (f" warnings: {warnings}" if warnings else "")).rstrip()
    return None


def _read_stdin(loop: asyncio.AbstractEventLoop, lines: asyncio.Queue[str | None]) -> None:
    for line in sys.stdin:
        loop.call_soon_threadsafe(lines.put_nowait, line.rstrip("\n"))
    loop.call_soon_threadsafe(lines.put_nowait, None)


async def _stream(
    orch: StreamingOrchestrator,
    message: str,
    console: Console,
    roots: list[Path] | None,
    *,
    friction_audit: bool | None = None,
) -> None:
    async for ev in orch.send(message, roots=roots, friction_audit=friction_audit):
        out = format_event(ev)
        if out is not None:
            console.print(out, end="" if ev.get("kind") == "chunk" else "\n", markup=False, highlight=False)


def _threads(orch: StreamingOrchestrator, console: Console) -> None:
    threads = orch.get_threads() if hasattr(orch, "get_threads") else {}
    rows = []
    for name, t in (threads or {}).items():
        if isinstance(t, dict):
            files = ", ".join(str(f) for f in t.get("owned_files") or [])
            rows.append(
                f"{name} | {t.get('role', '')} | {t.get('state', '')} | {t.get('tier', '')} | {files}"
            )
        else:
            rows.append(f"{name} | {t}")
    console.print("\n".join(rows) or "(no threads)")
    tasks = getattr(orch, "tasks", None)
    if tasks is not None:
        console.print(tasks.format_table())


def _workdir_file(orch: StreamingOrchestrator, arg: str) -> str | None:
    ctx = getattr(orch, "ctx", None)
    workdir = getattr(ctx, "workdir", None)
    if not workdir:
        return None
    root, path = Path(workdir).resolve(), (Path(workdir) / arg).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return None
    if path.is_file():
        return path.read_text(errors="replace")
    return None


def _board_read(board: Any, arg: str) -> str | None:
    if board is None:
        return None
    if isinstance(board, str):
        return board if arg in board else None
    if isinstance(board, dict):
        for key, content in board.items():
            if arg in str(key):
                return str(content)
        return None
    sections = board.list_sections() if hasattr(board, "list_sections") else []
    for sec in sections:
        stage, section = sec.get("stage", ""), sec.get("section", "")
        if arg in {stage, section, f"{stage}/{section}", sec.get("path", "")}:
            return board.read(stage=stage, section=section)
    for sec in sections:
        if arg in str(sec.get("path", "")):
            return board.read(stage=sec.get("stage"), section=sec.get("section"))
    return None


def _board(orch: StreamingOrchestrator, arg: str, console: Console) -> None:
    board = orch.get_board() if hasattr(orch, "get_board") else None
    artifacts = orch.get_artifacts()
    if not arg:
        console.print("Shared Board:")
        sections = board.list_sections() if hasattr(board, "list_sections") else []
        rows = [f"  {s.get('stage')}/{s.get('section')}  {s.get('path', '')}" for s in sections]
        if isinstance(board, dict):
            rows = [f"  {key}" for key in board]
        console.print("\n".join(rows) or "  (empty)")
        console.print("Artifacts:\n" + ("\n".join(f"  {name}" for name in artifacts) or "  (none)"))
        files = orch.list_workdir_files()
        console.print("Workdir:\n" + ("\n".join(f"  {name}" for name in files) or "  (none)"))
        return
    for name, content in artifacts.items():
        if arg in {name, Path(name).name, Path(name).stem}:
            console.print(content)
            return
    if (content := _board_read(board, arg)) is not None:
        console.print(content)
        return
    if (content := _workdir_file(orch, arg)) is not None:
        console.print(content)
        return
    console.print(f"(not found: {arg})")


async def _settle(task: asyncio.Task[Any], console: Console) -> None:
    try:
        await task
    except Exception as exc:
        console.print(f"\n✖ {type(exc).__name__}: {exc}")


async def run_tui(settings: Settings, *, roots: list[Path] | None = None) -> None:
    console, orch = Console(), StreamingOrchestrator(settings)
    loop, lines = asyncio.get_running_loop(), asyncio.Queue()
    threading.Thread(target=_read_stdin, args=(loop, lines), daemon=True).start()
    console.print(f"[bold]Research Harness[/] — {HELP}")
    busy: asyncio.Task[Any] | None = None
    try:
        while True:
            if busy is None:
                raw = await lines.get()
            else:
                getter = asyncio.create_task(lines.get())
                done, _ = await asyncio.wait({getter, busy}, return_when=asyncio.FIRST_COMPLETED)
                if busy in done:
                    getter.cancel()
                    await _settle(busy, console)
                    busy = None
                    continue
                raw = getter.result()
            if raw is None:
                break
            kind, arg, rest = parse_command(raw)
            if kind == "quit":
                break
            if kind == "help":
                console.print(HELP)
            elif kind == "steer":
                console.print(str(await orch.steer(arg or "active", rest)))
            elif kind == "threads":
                _threads(orch, console)
            elif kind == "board":
                _board(orch, arg, console)
            elif kind == "abort":
                console.print(str(await orch.abort()))
            elif busy is not None:
                if arg:
                    console.print(str(await orch.steer("orchestrator", arg)))
            elif arg:
                busy = asyncio.create_task(_stream(orch, arg, console, roots))
    finally:
        if busy is not None:
            busy.cancel()
            with contextlib.suppress(BaseException):
                await busy
        with contextlib.suppress(Exception):
            await orch.aclose()
        orch.close()


async def run_once(
    task: str,
    settings: Settings,
    *,
    roots: list[Path] | None = None,
    friction: bool = False,
) -> StreamingOrchestrator:
    console, orch = Console(), StreamingOrchestrator(settings)
    try:
        await _stream(orch, task, console, roots, friction_audit=friction or None)
    finally:
        with contextlib.suppress(Exception):
            await orch.aclose()
        orch.close()
    return orch

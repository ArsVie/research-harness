"""Command-line entry point: tui | run | serve | trace | replay | fork."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import replace
from pathlib import Path

from .config import Settings, split_model_spec
from .observability.inspector import RunInspector


def _settings(ns: argparse.Namespace) -> Settings:
    settings = Settings.from_env()
    provider = (getattr(ns, "provider", None) or settings.provider or "command-code").strip().lower()
    settings = replace(settings, provider=provider)
    if base_url := getattr(ns, "base_url", None):
        if provider == "local":
            settings = replace(settings, local_url=base_url)
        elif provider == "ollama":
            settings = replace(settings, ollama_url=base_url)
        else:
            settings = replace(settings, openai_base_url=base_url)
    if key_env := getattr(ns, "api_key_env", None):
        if key := os.environ.get(key_env, ""):
            if provider == "local":
                settings = replace(settings, local_api_key=key)
            else:
                settings = replace(settings, openai_api_key=key)
    if effort := getattr(ns, "effort", None):
        settings = replace(settings, thinking_effort=effort.strip().lower())
    if model := getattr(ns, "model", None):
        if provider == "local":
            settings = replace(settings, local_model=model)
        elif provider == "ollama":
            settings = replace(settings, ollama_model=model)
        elif provider == "command-code":
            _, base, inline_eff = split_model_spec(model)
            eff = settings.thinking_effort or inline_eff
            if eff:
                settings = replace(settings, model=model, fast_model=model, auditor_model=model)
            else:
                settings = replace(
                    settings,
                    fast_model=f"{base}:low",
                    model=f"{base}:medium",
                    auditor_model=f"{base}:high",
                )
        else:
            settings = replace(settings, openai_model=model, model=model)
    if getattr(ns, "friction", False):
        settings = replace(settings, enable_friction_audit=True)
    if getattr(ns, "no_llm_audit", False):
        settings = replace(settings, llm_audit=False)
    if getattr(ns, "ask_rerun", False):
        settings = replace(settings, auto_rerun=False)
    elif getattr(ns, "auto_rerun", False) or ns.command == "run":
        settings = replace(settings, auto_rerun=True)
    if getattr(ns, "max_reruns", None) is not None:
        settings = replace(settings, max_reruns=max(0, int(ns.max_reruns)))
    if getattr(ns, "role_tier", None):
        merged = ",".join(filter(None, [settings.role_tiers, *ns.role_tier]))
        settings = replace(settings, role_tiers=merged)
    if getattr(ns, "tier_model", None):
        merged = ",".join(filter(None, [settings.tier_models, *ns.tier_model]))
        settings = replace(settings, tier_models=merged)
    if getattr(ns, "tier_effort", None):
        merged = ",".join(filter(None, [settings.tier_efforts, *ns.tier_effort]))
        settings = replace(settings, tier_efforts=merged)
    return settings


def _add_model_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--provider",
        default=None,
        help="provider: command-code | openai | anthropic | openrouter | deepseek | local | ollama | or any custom OpenAI-compatible name",
    )
    p.add_argument("--model", help="model ID (optional @effort or :effort suffix)")
    p.add_argument("--base-url", help="custom OpenAI-compatible (or Ollama) base URL")
    p.add_argument("--api-key-env", help="env var name holding the API key (default: HARNESS_OPENAI_API_KEY / OPENAI_API_KEY)")
    p.add_argument("--effort", "--thinking", dest="effort", help="thinking effort: none | minimal | low | medium | high | xhigh")
    p.add_argument("--role-tier", action="append", default=[], metavar="ROLE=TIER")
    p.add_argument("--tier-model", action="append", default=[], metavar="TIER=MODEL")
    p.add_argument("--tier-effort", action="append", default=[], metavar="TIER=EFFORT")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="harness", description="Multi-agent research & software engineering harness")
    sub = parser.add_subparsers(dest="command", required=False)

    def network(p: argparse.ArgumentParser, *, prompt: bool) -> None:
        if prompt:
            p.add_argument("task")
        _add_model_args(p)
        p.add_argument("--root", action="append", type=Path, default=[])
        p.add_argument("--friction", action="store_true")
        p.add_argument("--no-llm-audit", action="store_true")
        p.add_argument("--max-reruns", type=int, default=None)

    tui = sub.add_parser("tui", help="interactive streaming TUI")
    network(tui, prompt=False)
    tui.add_argument("--auto-rerun", action="store_true")
    run = sub.add_parser("run", help="stream one task")
    network(run, prompt=True)
    run.add_argument("--ask-rerun", action="store_true")

    serve = sub.add_parser("serve", help="OpenAI-compatible gateway")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    _add_model_args(serve)
    serve.add_argument("--auto-rerun", action="store_true")
    serve.add_argument("--no-llm-audit", action="store_true")

    replay = sub.add_parser("replay", help="replay a run's events")
    replay.add_argument("run_dir", type=Path)
    replay.add_argument("--auto-rerun", action="store_true")
    replay.add_argument("--no-llm-audit", action="store_true")

    fork = sub.add_parser("fork", help="fork a run from a phase or event")
    fork.add_argument("run_dir", type=Path)
    fork.add_argument("--from", dest="from_ref", required=True)
    fork.add_argument("--message", default="")
    _add_model_args(fork)
    fork.add_argument("--auto-rerun", action="store_true")
    fork.add_argument("--no-llm-audit", action="store_true")

    trace = sub.add_parser("trace", help="summarize a run directory")
    trace.add_argument("run_dir", type=Path)
    return parser


def main(argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or (argv[0].startswith("-") and not any(a in {"-h", "--help"} for a in argv)):
        argv = ["tui", *argv]
    ns = _parser().parse_args(argv)
    if ns.command == "trace":
        print(RunInspector(ns.run_dir).format_summary())
        return
    settings = _settings(ns)
    if ns.command in {"replay", "fork"}:
        asyncio.run(_replay(ns, settings))
    elif ns.command == "serve":
        import uvicorn

        from .gateway.app import create_app

        uvicorn.run(create_app(settings), host=ns.host, port=ns.port)
    elif ns.command == "tui":
        from .tui import run_tui

        asyncio.run(run_tui(settings, roots=ns.root))
    else:
        from .tui import run_once

        asyncio.run(run_once(ns.task, settings, roots=ns.root, friction=ns.friction))


async def _replay(ns: argparse.Namespace, settings: Settings) -> None:
    from .tui.app import format_event
    from .orchestrator.engine import StreamingOrchestrator
    from rich.console import Console

    console, orch = Console(), StreamingOrchestrator(settings)
    try:
        stream = orch.replay_run(ns.run_dir) if ns.command == "replay" else orch.fork_from(
            ns.run_dir,
            from_ref=ns.from_ref,
            message=ns.message,
            provider=ns.provider,
            model=ns.model,
            auto_rerun=settings.auto_rerun,
            llm_audit=settings.llm_audit,
        )
        async for ev in stream:
            out = format_event(ev)
            if out is not None:
                console.print(out, end="" if ev.get("kind") == "chunk" else "\n", markup=False, highlight=False)
    finally:
        await orch.aclose()


if __name__ == "__main__":
    main()

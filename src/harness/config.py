"""Runtime settings, configurable intelligence tiers, custom OpenAI-compat endpoints, and Pi discovery."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, get_args, get_type_hints

_ENV_NAMES = {
    "pi_node": "PI_NODE_EXE",
    "pi_cli": "PI_CLI_JS",
}
_ENV_FALLBACKS = {
    "openai_base_url": ("HARNESS_OPENAI_BASE_URL", "OPENAI_BASE_URL"),
    "openai_api_key": ("HARNESS_OPENAI_API_KEY", "OPENAI_API_KEY"),
    "openai_model": ("HARNESS_OPENAI_MODEL",),
}
_TRUE = frozenset({"1", "true", "yes", "on"})

TIERS = ("fast", "balanced", "deep")
THINKING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})
DEFAULT_TIER_EFFORTS: dict[str, str] = {"fast": "low", "balanced": "medium", "deep": "high"}
DEFAULT_ROLE_TIERS: dict[str, str] = {
    "orchestrator": "deep",
    "auditor": "deep",
    "prd_spec": "deep",
    "implementation": "balanced",
    "qa": "balanced",
    "experiment": "balanced",
    "research": "fast",
    "friction": "fast",
}
_ROLE_ALIASES: dict[str, str] = {"prd": "prd_spec", "spec": "prd_spec"}

DEFAULT_PROVIDER_TIERS: dict[str, dict[str, str]] = {
    "command-code": {
        "fast": "deepseek/deepseek-v4.1-flash:low",
        "balanced": "deepseek/deepseek-v4.1-flash:medium",
        "deep": "deepseek/deepseek-v4.1-flash:high",
    },
    "local": {
        "fast": "Qwen3.6-35B-A3B",
        "balanced": "Qwen3.6-35B-A3B",
        "deep": "Qwen3.6-35B-A3B",
    },
    "ollama": {
        "fast": "qwen3:8b",
        "balanced": "qwen3:8b",
        "deep": "qwen3:8b",
    },
}
TIER_MAP = DEFAULT_PROVIDER_TIERS


BUILTIN_PI_PROVIDERS: frozenset[str] = frozenset({
    "command-code",
    "anthropic",
    "openai",
    "deepseek",
    "google",
    "groq",
    "mistral",
    "xai",
    "openrouter",
    "fireworks",
    "together",
    "huggingface",
    "moonshot",
    "minimax",
    "kimi",
})


@dataclass(frozen=True)
class ModelSpec:
    """Fully resolved provider, endpoint, credentials, model ID, and thinking effort."""

    provider: str
    model: str
    effort: str = ""
    base_url: str = ""
    api_key: str = ""
    tier: str = "balanced"

    @property
    def pi_model(self) -> str:
        if self.effort and self.effort != "none":
            return f"{self.model}:{self.effort}"
        return self.model

    @property
    def pi_target(self) -> str:
        base = self.model if self.model.startswith(f"{self.provider}/") else f"{self.provider}/{self.model}"
        if self.effort and self.effort != "none":
            return f"{base}:{self.effort}"
        return base

    @property
    def needs_custom_provider(self) -> bool:
        return self.provider != "fake" and (
            self.provider in {"local", "ollama"}
            or bool(self.base_url)
            or self.provider not in BUILTIN_PI_PROVIDERS
        )


@dataclass(frozen=True)
class Settings:
    provider: str = "command-code"
    model: str = "deepseek/deepseek-v4.1-flash:medium"
    fast_model: str = "deepseek/deepseek-v4.1-flash:low"
    auditor_model: str = "deepseek/deepseek-v4.1-flash:high"
    openai_base_url: str = ""
    openai_api_key: str = ""
    openai_model: str = ""
    local_url: str = "http://127.0.0.1:8080/v1"
    local_model: str = "Qwen3.6-35B-A3B"
    local_api_key: str = ""
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen3:8b"
    runs_dir: Path = Path("runs")
    memory_db: Path = Path("data/memory.db")
    memory_k: int = 5
    max_reruns: int = 2
    max_qa_impl_cycles: int = 3
    max_steps: int = 80
    max_expert_tool_calls: int = 30
    smoke_timeout_s: float = 60.0
    spike_timeout_s: float = 20.0
    web_timeout_s: float = 15.0
    context_window: int = 128000
    max_tokens: int = 16384
    enable_friction_audit: bool = False
    enable_web_search: bool = True
    llm_audit: bool = True
    enforce_stages: bool = True
    auto_rerun: bool = False
    pi_node: Path | None = None
    pi_cli: Path | None = None
    thinking_effort: str = ""
    tier_efforts: str = ""
    tier_fast: str = ""
    tier_balanced: str = ""
    tier_deep: str = ""
    tier_models: str = ""
    role_tiers: str = ""
    role_tool_budgets: str = ""

    @classmethod
    def from_env(cls) -> Settings:
        hints = get_type_hints(cls)
        values: dict[str, Any] = {}
        for f in fields(cls):
            env_keys = _ENV_FALLBACKS.get(
                f.name, (_ENV_NAMES.get(f.name, f"HARNESS_{f.name.upper()}"),)
            )
            for key in env_keys:
                if raw := os.environ.get(key):
                    values[f.name] = _parse(hints[f.name], raw)
                    break
        return cls(**values)


def _parse_kv_map(raw: str) -> dict[str, str]:
    """Parse either a JSON object or comma-separated ``key=value`` pairs."""
    text = (raw or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return {str(k).strip().lower(): str(v).strip() for k, v in obj.items() if str(k).strip()}
        except json.JSONDecodeError:
            pass
    out: dict[str, str] = {}
    for item in text.split(","):
        if "=" not in item:
            continue
        k, v = item.split("=", 1)
        if k.strip() and v.strip():
            out[k.strip().lower()] = v.strip()
    return out


def split_model_spec(raw: str) -> tuple[str | None, str, str]:
    """Parse ``[provider::]model[@effort | :effort]`` without clobbering Ollama tags like ``qwen3:8b``."""
    text = (raw or "").strip()
    provider: str | None = None
    if "::" in text:
        head, tail = text.split("::", 1)
        if head.strip():
            provider = head.strip().lower()
            text = tail.strip()
    effort = ""
    if "@" in text:
        base, cand = text.rsplit("@", 1)
        if cand.strip().lower() in THINKING_EFFORTS:
            text, effort = base.strip(), cand.strip().lower()
    elif ":" in text:
        base, cand = text.rsplit(":", 1)
        if cand.strip().lower() in THINKING_EFFORTS:
            text, effort = base.strip(), cand.strip().lower()
    return provider, text, effort


def resolve_role_tier(settings: Settings, role: str) -> str:
    """Map an agent role to its configured intelligence tier (``fast | balanced | deep``)."""
    raw_role = (role or "").strip().lower()
    canonical = _ROLE_ALIASES.get(raw_role, raw_role)
    overrides = _parse_kv_map(settings.role_tiers)
    for key in (raw_role, canonical):
        if (chosen := overrides.get(key, "").lower()) in TIERS:
            return chosen
    return DEFAULT_ROLE_TIERS.get(canonical, "balanced")


DEFAULT_ROLE_TOOL_BUDGETS: dict[str, int] = {
    "orchestrator": 80,
    "research": 25,
    "prd_spec": 35,
    "experiment": 45,
    "implementation": 60,
    "qa": 50,
}


def resolve_role_tool_budget(settings: Settings, role: str) -> int:
    """Resolve max tool calls for a role, falling back to per-role defaults."""
    raw_role = (role or "").strip().lower()
    canonical = _ROLE_ALIASES.get(raw_role, raw_role)
    overrides = _parse_kv_map(getattr(settings, "role_tool_budgets", ""))
    for key in (raw_role, canonical):
        if raw_val := overrides.get(key):
            try:
                parsed = int(raw_val)
                if parsed >= 1:
                    return parsed
            except ValueError:
                pass
    if canonical == "orchestrator":
        return max(1, int(getattr(settings, "max_steps", 80)))
    expert_override = int(getattr(settings, "max_expert_tool_calls", 30))
    if expert_override != 30:
        return max(1, expert_override)
    return DEFAULT_ROLE_TOOL_BUDGETS.get(canonical, max(1, expert_override))


def _raw_tier_model(settings: Settings, tier: str) -> str:
    if override := getattr(settings, f"tier_{tier}", ""):
        return override
    if override := _parse_kv_map(settings.tier_models).get(tier, ""):
        return override
    provider = (settings.provider or "command-code").strip().lower()
    if provider == "local":
        return settings.local_model
    if provider == "ollama":
        return settings.ollama_model
    if provider == "command-code":
        if tier == "fast":
            return settings.fast_model
        if tier == "balanced":
            return settings.model
        if tier == "deep":
            return settings.auditor_model
    if settings.openai_model:
        return settings.openai_model
    if settings.model != Settings.model:
        return settings.model
    return DEFAULT_PROVIDER_TIERS.get(provider, {}).get(tier, settings.local_model)


def _endpoint_for(settings: Settings, provider: str) -> tuple[str, str]:
    if provider == "local":
        return settings.local_url, settings.local_api_key or settings.openai_api_key
    if provider == "ollama":
        base = settings.ollama_url.rstrip("/")
        return (base if base.endswith("/v1") else f"{base}/v1"), ""
    if provider in {"command-code", "fake"}:
        return "", ""
    explicit_url = settings.openai_base_url or (
        settings.local_url if settings.local_url != Settings.local_url else ""
    )
    api_key = settings.openai_api_key or settings.local_api_key
    if provider in BUILTIN_PI_PROVIDERS:
        return explicit_url, api_key
    return explicit_url or "https://api.openai.com/v1", api_key


def resolve_model_spec(
    settings: Settings,
    *,
    tier: str | None = None,
    role: str = "",
    model: str | None = None,
    effort: str | None = None,
) -> ModelSpec:
    """Resolve provider, clean model ID, thinking effort, base URL, and API key."""
    chosen_tier = tier if tier in TIERS else (resolve_role_tier(settings, role) if role else "balanced")
    has_explicit_model = bool(
        model
        or getattr(settings, f"tier_{chosen_tier}", "")
        or _parse_kv_map(settings.tier_models).get(chosen_tier, "")
    )
    raw = model if model else _raw_tier_model(settings, chosen_tier)
    inline_provider, clean_model, inline_effort = split_model_spec(raw)
    provider = (inline_provider or settings.provider or "command-code").strip().lower()

    tier_eff = _parse_kv_map(settings.tier_efforts).get(chosen_tier, "").lower()
    global_eff = (settings.thinking_effort or "").strip().lower()
    explicit_eff = (effort or "").strip().lower()

    order = (
        (explicit_eff, inline_effort, tier_eff, global_eff)
        if has_explicit_model
        else (explicit_eff, tier_eff, global_eff, inline_effort)
    )
    resolved_effort = ""
    for cand in order:
        if cand in THINKING_EFFORTS:
            resolved_effort = cand
            break
    if not resolved_effort and provider == "command-code" and not has_explicit_model:
        resolved_effort = DEFAULT_TIER_EFFORTS.get(chosen_tier, "")

    if not clean_model:
        _, clean_model, _ = split_model_spec(_raw_tier_model(settings, chosen_tier))
    base_url, api_key = _endpoint_for(settings, provider)
    return ModelSpec(
        provider=provider,
        model=clean_model,
        effort=resolved_effort,
        base_url=base_url,
        api_key=api_key,
        tier=chosen_tier,
    )


def resolve_model(settings: Settings, tier: str = "balanced") -> str:
    """Map an intelligence tier to the provider's configured model identifier string."""
    spec = resolve_model_spec(settings, tier=tier)
    default_provider = (settings.provider or "command-code").strip().lower()
    prefix = f"{spec.provider}::" if spec.provider != default_provider else ""
    if spec.effort:
        return f"{prefix}{spec.model}@{spec.effort}"
    return f"{prefix}{spec.model}"


def resolve_role_model(
    settings: Settings, role: str, tier: str | None = None
) -> tuple[str, str]:
    """Resolve ``(tier, model)`` for a role, honoring explicit tier and Settings overrides."""
    chosen_tier = tier if tier in TIERS else resolve_role_tier(settings, role)
    return chosen_tier, resolve_model(settings, chosen_tier)


def escalate_tier(tier: str) -> str:
    """Return the next tier up: fast -> balanced -> deep -> deep."""
    return {"fast": "balanced", "balanced": "deep", "deep": "deep"}.get(tier, "deep")


def _parse(kind: Any, raw: str) -> Any:
    kind = next(a for a in get_args(kind) or (kind,) if a is not type(None))
    if kind is bool:
        return raw.strip().lower() in _TRUE
    return kind(raw)


def resolve_pi_paths(settings: Settings) -> tuple[Path, Path | None]:
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "pi-node" / "current"
    win_node = root / "node.exe"
    win_cli = root / "node_modules" / "@earendil-works" / "pi-coding-agent" / "dist" / "cli.js"
    if settings.pi_node or settings.pi_cli:
        return settings.pi_node or Path(shutil.which("node") or win_node), settings.pi_cli or win_cli
    if win_node.is_file() and win_cli.is_file():
        return win_node, win_cli
    if pi_bin := shutil.which("pi"):
        return Path(pi_bin), None
    return win_node, win_cli

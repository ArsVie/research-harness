"""The only hashing site in the harness: reproducible experiment keys."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def repro_key(
    inputs: dict[str, Any] | None,
    config: dict[str, Any] | None,
    *,
    total_configs: int,
    code: str = "",
) -> str | None:
    """Key a spike run only when inputs are explicit and configs vary."""
    if not inputs or total_configs <= 1:
        return None
    payload: dict[str, Any] = {"inputs": inputs, "config": config or {}}
    if code:
        payload["code"] = code
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

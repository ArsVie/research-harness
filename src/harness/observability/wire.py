"""Verbatim wire dumps: one pretty JSON per exchange + JSONL index."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


class WireDump:
    """Writes `<wire_dir>/NNNNN_<agent>.json` and appends to `index.jsonl`."""

    def __init__(self, wire_dir: Path) -> None:
        self.wire_dir = Path(wire_dir)

    def _next_seq(self) -> int:
        try:
            prefixes = [
                int(p.name.split("_", 1)[0])
                for p in self.wire_dir.glob("*.json")
                if p.name.split("_", 1)[0].isdigit()
            ]
        except OSError:
            prefixes = []
        return (max(prefixes) + 1) if prefixes else 1

    def save(
        self,
        agent: str,
        phase: str,
        request: Any,
        response: Any,
    ) -> dict[str, Any]:
        """Never raises into call paths; returns the summary record it persists."""
        seq = 0
        record: dict[str, Any] = {}
        try:
            self.wire_dir.mkdir(parents=True, exist_ok=True)
            seq = self._next_seq()
            ts = time.time()
            name = f"{seq:05d}_{agent}.json"
            payload = {
                "seq": seq,
                "ts": ts,
                "agent": agent,
                "phase": phase,
                "request": request,
                "response": response,
            }
            (self.wire_dir / name).write_text(
                json.dumps(payload, indent=2, ensure_ascii=False, default=str),
                encoding="utf-8",
            )
            record = {"seq": seq, "ts": ts, "agent": agent, "phase": phase, "file": name}
            with (self.wire_dir / "index.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except Exception:
            pass
        return record

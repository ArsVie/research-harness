"""Shared sectioned coordination board under ``<run_dir>/board/<stage>/<section>.md``."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..observability.events import EventLog


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-") or "notes"


def _normalize(stage: str | None, section: str | None) -> tuple[str | None, str | None]:
    if stage:
        raw_stage = stage.strip().lstrip("./")
        if raw_stage.startswith("board/"):
            raw_stage = raw_stage[len("board/"):]
        if "/" in raw_stage and not section:
            raw_stage, _, section = raw_stage.partition("/")
        stage = raw_stage
    if section:
        raw_sec = section.strip().lstrip("./")
        if raw_sec.startswith("board/"):
            raw_sec = raw_sec[len("board/"):]
        if stage and raw_sec.lower().startswith(f"{_slug(stage)}/"):
            raw_sec = raw_sec.split("/", 1)[1]
        elif "/" in raw_sec:
            raw_sec = raw_sec.rsplit("/", 1)[-1]
        if raw_sec.lower().endswith(".md"):
            raw_sec = raw_sec[:-3]
        section = raw_sec
    return stage, section


class SharedBoard:
    def __init__(self, run_dir: Path, events: EventLog) -> None:
        self.root = Path(run_dir) / "board"
        self.events = events

    def write(
        self,
        stage: str,
        section: str,
        content: str,
        *,
        agent: str = "",
        parent_id: str | None = None,
    ) -> Path:
        norm_stage, norm_sec = _normalize(stage, section)
        s, sec = _slug(norm_stage or stage), _slug(norm_sec or section)
        path = self.root / s / f"{sec}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content.rstrip() + "\n", encoding="utf-8")
        self.events.append(
            "board/write",
            phase=s,
            agent=agent,
            data={"stage": s, "section": sec, "path": str(path), "chars": len(content)},
            parent_id=parent_id,
        )
        return path

    def read(self, stage: str | None = None, section: str | None = None) -> str:
        stage, section = _normalize(stage, section)
        if stage and section:
            path = self.root / _slug(stage) / f"{_slug(section)}.md"
            return path.read_text(encoding="utf-8") if path.is_file() else ""
        if stage:
            stage_dir = self.root / _slug(stage)
            files = sorted(stage_dir.glob("*.md")) if stage_dir.is_dir() else []
            if not files:
                return "(empty)"
            return "\n\n".join(f"### {p.stem}\n{p.read_text(encoding='utf-8')}" for p in files)
        sections = self.list_sections()
        if not sections:
            return "(board is empty)"
        return "\n".join(f"- {i['stage']}/{i['section']} ({i['chars']} chars)" for i in sections)

    def list_sections(self) -> list[dict[str, Any]]:
        if not self.root.is_dir():
            return []
        return sorted(
            (
                {
                    "stage": p.parent.name,
                    "section": p.stem,
                    "path": str(p),
                    "chars": p.stat().st_size,
                }
                for p in self.root.glob("*/*.md")
            ),
            key=lambda i: (i["stage"], i["section"]),
        )

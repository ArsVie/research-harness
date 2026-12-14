"""Event-backed Task Tracker shared by the Orchestrator and every expert."""

from __future__ import annotations

from typing import Any

from harness.observability.events import EventLog, derive_tasks

__all__ = ["VALID_STATUSES", "TaskTracker"]

VALID_STATUSES = frozenset({"pending", "in_progress", "blocked", "done", "failed", "stale"})


class TaskTracker:
    def __init__(self, events: EventLog) -> None:
        self.events = events

    def _all(self) -> list[dict[str, Any]]:
        return derive_tasks(self.events.read())

    def create(
        self,
        title: str,
        *,
        stage: str,
        owner: str = "",
        depends_on: list[str] | None = None,
        artifact: str = "",
        task_id: str = "",
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        existing = self._all()
        existing_ids = {str(t.get("id", "")) for t in existing}
        requested = task_id.strip()
        if requested and requested not in existing_ids:
            tid = requested
        else:
            nums = [int(t["id"][1:]) for t in existing if str(t.get("id", "")).startswith("T")
                    and str(t["id"])[1:].isdigit()]
            tid = f"T{max(nums, default=0) + 1}"
        task = {
            "id": tid,
            "stage": stage.strip(),
            "title": title.strip(),
            "owner": owner.strip(),
            "status": "pending",
            "depends_on": list(depends_on or []),
            "attempt": 1,
            "artifact": artifact.strip(),
            "notes": "",
        }
        self.events.append(
            "task/create",
            phase=task["stage"],
            agent=task["owner"] or "orchestrator",
            data=task,
            parent_id=parent_id,
        )
        return task

    def update(
        self,
        task_id: str,
        *,
        status: str | None = None,
        owner: str | None = None,
        notes: str = "",
        artifact: str | None = None,
        increment_attempt: bool = False,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        existing = next((t for t in self._all() if t.get("id") == task_id), None)
        if existing is None:
            raise KeyError(f"unknown task: {task_id}")
        if status is not None and status not in VALID_STATUSES:
            raise ValueError(f"invalid status: {status}")
        attempt = existing["attempt"] + 1 if increment_attempt else None
        patch = {
            "id": task_id,
            "status": status,
            "owner": owner,
            "notes": notes,
            "artifact": artifact,
            "attempt": attempt,
        }
        self.events.append(
            "task/update",
            phase=existing["stage"],
            agent=owner or existing["owner"] or "orchestrator",
            data=patch,
            parent_id=parent_id,
        )
        result = dict(existing)
        for key, value in patch.items():
            if key != "id" and value is not None and value != "":
                result[key] = value
        return result

    def list(self, *, stage: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        tasks = self._all()
        if stage is not None:
            tasks = [t for t in tasks if t.get("stage") == stage]
        if status is not None:
            tasks = [t for t in tasks if t.get("status") == status]
        return tasks

    def format_table(self) -> str:
        tasks = self._all()
        if not tasks:
            return "(no tasks)"
        rows = []
        for t in tasks:
            title = str(t.get("title", ""))
            notes = str(t.get("notes", ""))
            if notes:
                title = f"{title} [{notes}]"
            rows.append([
                str(t.get("id", "")),
                str(t.get("stage", "")),
                str(t.get("status", "")),
                str(t.get("owner", "")),
                str(t.get("attempt", "")),
                title,
            ])
        header = ["ID", "STAGE", "STATUS", "OWNER", "TRY", "TITLE"]
        widths = [max(len(row[i]) for row in [header, *rows]) for i in range(len(header))]
        lines = [" | ".join(cell.ljust(widths[i]) for i, cell in enumerate(header)).rstrip()]
        lines.append("-+-".join("-" * w for w in widths))
        for row in rows:
            lines.append(" | ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
        return "\n".join(lines)

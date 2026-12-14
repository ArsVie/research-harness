from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    run_id TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '',
    repro_key TEXT,
    created_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
    title, body, tags, content='entries', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS entries_ai AFTER INSERT ON entries BEGIN
    INSERT INTO entries_fts(rowid, title, body, tags)
    VALUES (new.id, new.title, new.body, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS entries_ad AFTER DELETE ON entries BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, title, body, tags)
    VALUES ('delete', old.id, old.title, old.body, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS entries_au AFTER UPDATE ON entries BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, title, body, tags)
    VALUES ('delete', old.id, old.title, old.body, old.tags);
    INSERT INTO entries_fts(rowid, title, body, tags)
    VALUES (new.id, new.title, new.body, new.tags);
END;
CREATE INDEX IF NOT EXISTS idx_entries_repro_key ON entries(repro_key);
"""

_COLUMNS = "id, kind, run_id, title, body, tags, repro_key, created_at"
_WORD = re.compile(r"\w+")


class MemoryStore:
    """SQLite FTS5 auto-memory; open read-only with ``read_only=True`` for inspection."""

    def __init__(self, db_path: Path, *, read_only: bool = False) -> None:
        self.path = Path(db_path)
        if read_only:
            uri = f"{self.path.resolve().as_uri()}?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.path, check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)
        self._conn.row_factory = sqlite3.Row

    def close(self) -> None:
        self._conn.close()

    def add(
        self,
        kind: str,
        run_id: str,
        title: str,
        body: str,
        *,
        tags: str = "",
        repro_key: str | None = None,
    ) -> int:
        row = self._conn.execute(
            "INSERT INTO entries(kind, run_id, title, body, tags, repro_key, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                kind,
                run_id,
                title,
                body,
                tags,
                repro_key,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ),
        )
        self._conn.commit()
        return int(row.lastrowid)

    def find_by_repro_key(self, repro_key: str) -> dict[str, Any] | None:
        if not repro_key:
            return None
        row = self._conn.execute(
            f"SELECT {_COLUMNS} FROM entries WHERE repro_key = ? ORDER BY id DESC LIMIT 1",
            (repro_key,),
        ).fetchone()
        return dict(row) if row else None

    def search(self, query: str, *, limit: int = 5, kind: str | None = None) -> list[dict[str, Any]]:
        words = _WORD.findall(query)
        if not words or limit <= 0:
            return []
        match = " OR ".join(f'"{w}"' for w in words)
        sql = (
            f"SELECT e.{_COLUMNS.replace(', ', ', e.')} FROM entries_fts f "
            "JOIN entries e ON e.id = f.rowid WHERE entries_fts MATCH ?"
        )
        params: list[Any] = [match]
        if kind:
            sql += " AND e.kind = ?"
            params.append(kind)
        sql += " ORDER BY bm25(entries_fts) LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self._conn.execute(sql, params)]

    def recent(self, limit: int = 20, *, kind: str | None = None) -> list[dict[str, Any]]:
        sql = f"SELECT {_COLUMNS} FROM entries"
        params: list[Any] = []
        if kind:
            sql += " WHERE kind = ?"
            params.append(kind)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self._conn.execute(sql, params)]

    def format_context(self, query: str, *, limit: int = 5) -> str:
        hits = self.search(query, limit=limit)
        if not hits:
            return ""
        lines = ["## Prior Verified Findings & Experiments"]
        for hit in hits:
            body = " ".join(hit["body"].split())
            if len(body) > 320:
                body = body[:317] + "..."
            lines.append(f"- `mem:{hit['id']}` [{hit['kind']}] {hit['title']} — {body}")
        return "\n".join(lines)

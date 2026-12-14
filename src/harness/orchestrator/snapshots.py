"""Versioned run snapshots, unified diffs, and rollback (no hashing)."""

from __future__ import annotations

import difflib
import json
import shutil
from pathlib import Path
from typing import Any

_SKIP = shutil.ignore_patterns("__pycache__", "*.pyc")


def _rel_files(root: Path) -> list[str]:
    if not root.is_dir():
        return []
    return sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    )


def _version_num(name: str) -> int:
    return int(name[1:]) if name.startswith("v") and name[1:].isdigit() else 0


def save_snapshot(run_dir: Path, workdir: Path, *, reason: str) -> dict[str, Any]:
    """Copy current artifacts and workdir into ``<run_dir>/snapshots/v<N>``."""
    base = Path(run_dir) / "snapshots"
    base.mkdir(parents=True, exist_ok=True)
    existing = [_version_num(p.name) for p in base.iterdir() if p.is_dir()]
    version = f"v{max(existing, default=0) + 1}"
    snap = base / version
    snap.mkdir(parents=True, exist_ok=True)
    artifacts = Path(run_dir) / "artifacts"
    if artifacts.is_dir():
        shutil.copytree(artifacts, snap / "artifacts", ignore=_SKIP)
    if Path(workdir).is_dir():
        shutil.copytree(workdir, snap / "workdir", ignore=_SKIP)
    meta = {"version": version, "reason": reason, "files": _rel_files(Path(workdir))}
    (snap / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta


def list_snapshots(run_dir: Path) -> list[dict[str, Any]]:
    """Return saved snapshot metadata ordered v1, v2, ..."""
    base = Path(run_dir) / "snapshots"
    if not base.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for snap in sorted((p for p in base.iterdir() if p.is_dir()), key=lambda p: _version_num(p.name)):
        meta_path = snap / "meta.json"
        if meta_path.is_file():
            try:
                out.append(json.loads(meta_path.read_text(encoding="utf-8")))
                continue
            except json.JSONDecodeError:
                pass
        out.append({"version": snap.name, "reason": "", "files": _rel_files(snap / "workdir")})
    return out


def diff_snapshot(run_dir: Path, workdir: Path, version: str | None = None) -> str:
    """Unified diff from snapshot ``version`` (default latest) to current state."""
    snaps = list_snapshots(run_dir)
    if not snaps:
        return "(no snapshots)"
    chosen = version or snaps[-1]["version"]
    snap = Path(run_dir) / "snapshots" / chosen
    if not snap.is_dir():
        return f"(snapshot not found: {chosen})"
    chunks: list[str] = []
    for label, old_root, new_root in (
        ("workdir", snap / "workdir", Path(workdir)),
        ("artifacts", snap / "artifacts", Path(run_dir) / "artifacts"),
    ):
        names = sorted(set(_rel_files(old_root)) | set(_rel_files(new_root)))
        for rel in names:
            old_p, new_p = old_root / rel, new_root / rel
            old_lines = old_p.read_text(encoding="utf-8", errors="replace").splitlines(True) if old_p.is_file() else []
            new_lines = new_p.read_text(encoding="utf-8", errors="replace").splitlines(True) if new_p.is_file() else []
            diff = list(
                difflib.unified_diff(
                    old_lines, new_lines, fromfile=f"{chosen}/{label}/{rel}", tofile=f"current/{label}/{rel}"
                )
            )
            if diff:
                chunks.append("".join(diff))
    return "\n".join(chunks) if chunks else "(no changes)"


def rollback_snapshot(run_dir: Path, workdir: Path, version: str) -> dict[str, Any]:
    """Restore ``artifacts/`` and ``workdir/`` from ``<run_dir>/snapshots/<version>``."""
    snap = Path(run_dir) / "snapshots" / version
    if not snap.is_dir():
        raise FileNotFoundError(f"snapshot not found: {version}")
    for src, dst in ((snap / "workdir", Path(workdir)), (snap / "artifacts", Path(run_dir) / "artifacts")):
        if dst.is_dir():
            shutil.rmtree(dst)
        if src.is_dir():
            shutil.copytree(src, dst, ignore=_SKIP)
        else:
            dst.mkdir(parents=True, exist_ok=True)
    return {"ok": True, "version": version, "files": _rel_files(Path(workdir))}

"""Deterministic validation rules: pure checks, no hashing."""

from __future__ import annotations

import ast
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

_SECRET_ENV = re.compile(r"(?:_KEY|_TOKEN|_SECRET|_PASSWORD|_CREDENTIAL|API_KEY|AUTH)$", re.I)
_QA_FAIL = re.compile(
    r"(?:\bexit(?:\s+code|ed)?\s*[:=]?\s*[1-9]\d*\b|\b[1-9]\d*\s+(?:tests?\s+)?(?:failed|failures?)\b|(?:^|\s)(?:FAILED|FAIL:)\b)"
)
_QA_ZERO_FAIL = re.compile(r"\b0\s+failed\b", re.I)


def _safe_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}

_INFERENCE = re.compile(r"inference\([^)]+\)\s*[:\-]?\s*\S", re.I)
_REFUSAL = re.compile(r"\b(cannot|can't|can not|unable|no puedo|no es posible)\b", re.I)
_REFERENCE = re.compile(
    r"(?:https?://\S+|\b(?:file|exp|mem):[\w.\-/]+|[\w.\-/]+\.(?:py|md|json|txt|csv|pdf))\b",
    re.I,
)
STAGES = ("planning", "prd", "spec", "implementation", "qa")


def check_verbatim_fidelity(
    user_prompt: str,
    phase_artifacts: dict[str, str],
    extracts: dict[str, str] | None = None,
) -> list[str]:
    """Every phase artifact must carry the verbatim request (or a declared verbatim extract)."""
    extracts = extracts or {}
    violations: list[str] = []
    for phase, artifact in phase_artifacts.items():
        expected = extracts.get(phase, user_prompt)
        if expected not in user_prompt:
            violations.append(f"{phase}: declared verbatim extract is not a substring of the user prompt")
        elif not artifact.strip():
            violations.append(f"{phase}: artifact is missing")
        elif expected not in artifact:
            violations.append(f"{phase}: artifact does not contain the verbatim user request")
    return violations


def check_stage_deterministic(
    stage: str,
    *,
    user_prompt: str,
    artifacts: dict[str, str],
    workdir: Path,
    known_sources: set[str] | None = None,
    roots: list[Path] | None = None,
    extracts: dict[str, str] | None = None,
    evidence_block: str = "",
    smoke_timeout_s: float = 60.0,
) -> tuple[list[str], list[str]]:
    """Stage-scoped deterministic validation (zero LLM calls)."""
    stage = stage.strip().lower()
    violations: list[str] = []
    warnings: list[str] = []
    if stage == "planning":
        body = artifacts.get("planning", "")
        violations += check_verbatim_fidelity(user_prompt, {"planning": body}, extracts)
        violations += check_source_attribution(body, "", known_sources=known_sources, roots=roots)
        if "UNVERIFIED:" in evidence_block:
            warnings.append("web research returned unverified/empty results")
    elif stage == "prd":
        key = "prd" if "prd" in artifacts else "prd_spec"
        body = artifacts.get(key, "")
        violations += check_verbatim_fidelity(user_prompt, {key: body}, extracts)
        violations += check_source_attribution("", body, known_sources=known_sources, roots=roots)
        if body.strip() and not any(
            w in body.lower() for w in ("requirement", "goal", "user", "scope", "acceptance", "prd")
        ):
            violations.append("prd: missing explicit requirements/goals section")
    elif stage == "spec":
        key = "spec" if "spec" in artifacts else "prd_spec"
        body = artifacts.get(key, "")
        violations += check_verbatim_fidelity(user_prompt, {key: body}, extracts)
        violations += check_source_attribution("", body, known_sources=known_sources, roots=roots)
        if body.strip() and not any(
            w in body.lower()
            for w in ("spec", "interface", "api", "schema", "function", "class", "module", "test", "smoke")
        ):
            violations.append("spec: missing technical spec / interface details")
    elif stage == "implementation":
        impl_md = artifacts.get("implementation", "")
        if impl_md:
            violations += check_verbatim_fidelity(user_prompt, {"implementation": impl_md}, extracts)
        violations += check_runnable_mvp(workdir, impl_md, timeout_s=smoke_timeout_s)
    elif stage == "qa":
        qa_md = artifacts.get("qa", "")
        violations += check_verbatim_fidelity(user_prompt, {"qa": qa_md}, extracts)
        if qa_md.strip() and not any(
            w in qa_md.lower() for w in ("exit", "pass", "ok", "verified", "test", "transcript", "smoke")
        ):
            violations.append("qa: missing observed execution / verification result")
        elif qa_md.strip():
            scrubbed = _QA_ZERO_FAIL.sub("", qa_md)
            if match := _QA_FAIL.search(scrubbed):
                violations.append(f"qa: report contains failure/non-zero exit ({match.group(0).strip()})")
    else:
        violations.append(f"unknown stage: {stage}")
    return violations, warnings


def check_source_attribution(
    plan_md: str,
    spec_md: str,
    *,
    known_sources: set[str] | None = None,
    roots: list[Path] | None = None,
) -> list[str]:
    """Every ``PIVOTAL:`` claim must carry a resolvable ``-> <source>``."""
    violations: list[str] = []
    for label, md in (("plan", plan_md), ("spec", spec_md)):
        for lineno, line in enumerate(md.splitlines(), 1):
            if "PIVOTAL:" not in line:
                continue
            body = line.split("PIVOTAL:", 1)[1]
            segments = [s.strip() for s in body.split("->")[1:] if s.strip()]
            if not segments:
                violations.append(f"{label}:{lineno}: PIVOTAL claim has no -> source")
            elif not any(_source_ok(s, known_sources, roots) for s in segments):
                violations.append(
                    f"{label}:{lineno}: PIVOTAL claim has an unresolved or invalid -> source ({segments[-1]!r}; "
                    "use a URL, exp:<id>, mem:<id>, inference(<basis>): <reason>, or an existing file path)"
                )
    return violations


def check_runnable_mvp(workdir: Path, impl_md: str = "", *, timeout_s: float = 60.0) -> list[str]:
    """Workdir holds generated files, Python parses, and the smoke/test command exits zero."""
    workdir = Path(workdir)
    if not workdir.is_dir():
        return [f"workdir not found: {workdir}"]
    files = [p for p in workdir.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    violations = [] if files else ["workdir has no generated files"]
    for path in (p for p in files if p.suffix == ".py"):
        try:
            ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
        except SyntaxError as exc:
            violations.append(f"{path.relative_to(workdir)}:{exc.lineno}: syntax error: {exc.msg}")
    command = _smoke_command(impl_md, files, workdir)
    if not command:
        return violations
    try:
        proc = subprocess.run(
            command,
            cwd=workdir,
            env=_safe_env(),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return violations + [f"smoke command timed out: {' '.join(command)}"]
    if proc.returncode:
        output = (proc.stderr or proc.stdout).strip().splitlines()
        violations.append(f"smoke command exited {proc.returncode}: {output[-1] if output else ''}")
    return violations


def validate_response(
    user_prompt: str,
    response: str,
    *,
    mode: str = "",
    available_artifacts: list[str] | None = None,
    known_sources: set[str] | None = None,
    workdir_files: list[str] | None = None,
) -> list[str]:
    """Response validation by construction: non-empty, grounded, real exp:/file: citations."""
    violations = [] if user_prompt.strip() else ["user prompt is empty"]
    if not response.strip():
        return violations + ["response is empty"]
    artifacts = available_artifacts or []
    references = _REFERENCE.findall(response) + [a for a in artifacts if a in response]
    if mode == "question" and artifacts and not references:
        violations.append("answer cites no artifact, source or file")
    elif artifacts and not references and _REFUSAL.search(response):
        violations.append("refusal despite available artifacts")

    seen: set[str] = set()
    if known_sources is not None:
        for spike_id in re.findall(r"\bexp:([^\s,)\]`]+)", response):
            spike_id = _clean_ref(spike_id)
            if f"exp:{spike_id}" not in known_sources and spike_id not in known_sources:
                _add_violation(violations, seen, f"cited unknown spike: exp:{spike_id}")
    if artifacts or workdir_files or known_sources:
        pool = _reference_pool(artifacts, workdir_files or [], known_sources)
        for path in re.findall(r"\bfile:([^\s,)\]`]+)", response):
            path = _clean_ref(path)
            if not _known_ref(path, pool, known_sources):
                _add_violation(violations, seen, f"cited nonexistent file: {path}")
        if mode == "question" and workdir_files is not None:
            for ref in _INLINE_FILE.findall(_URL.sub(" ", response)):
                ref = _clean_ref(ref)
                if not _known_ref(ref, pool, known_sources):
                    _add_violation(violations, seen, f"cited nonexistent file: {ref}")
    return violations


_URL = re.compile(r"https?://\S+")
_TAGGED = re.compile(r"\b(exp|mem|file):([^\s,)\]`]+)")
_INLINE_FILE = re.compile(r"(?<![\w:/])((?:[\w.\-]+/)*[\w.\-]+\.(?:py|md))\b")
_ARTIFACT_FILES = {
    "planning": "plan.md",
    "plan": "plan.md",
    "prd": "prd.md",
    "spec": "spec.md",
    "prd_spec": "prd_spec.md",
    "implementation": "implementation.md",
    "qa": "qa.md",
}


def _clean_ref(ref: str) -> str:
    return re.sub(r":L\d+(?:-L\d+)?$", "", ref.strip().strip("`").rstrip(".,;:"))


def _add_ref(pool: set[str], raw: str) -> None:
    raw = _clean_ref(raw)
    if not raw or _URL.match(raw):
        return
    pool.add(raw)
    pool.add(Path(raw).name)
    if raw.startswith(("exp:", "file:", "mem:")):
        value = raw.split(":", 1)[1]
        pool.add(value)
        pool.add(Path(value).name)


def _reference_pool(
    artifacts: list[str], workdir_files: list[str], known_sources: set[str] | None
) -> set[str]:
    pool: set[str] = set()
    for raw in (*artifacts, *workdir_files, *(known_sources or ())):
        _add_ref(pool, raw)
    for raw in (*artifacts, *workdir_files):
        stem = Path(_clean_ref(raw)).stem.lower()
        name = Path(_clean_ref(raw)).name.lower()
        for key, filename in _ARTIFACT_FILES.items():
            if stem == key or name == filename:
                _add_ref(pool, filename)
    return pool


def _known_ref(ref: str, pool: set[str], known_sources: set[str] | None) -> bool:
    known = known_sources or set()
    return ref in pool or ref in known or Path(ref).name in pool or Path(ref).name in known


def _add_violation(violations: list[str], seen: set[str], violation: str) -> None:
    if violation not in seen:
        seen.add(violation)
        violations.append(violation)


def _source_ok(source: str, known_sources: set[str] | None, roots: list[Path] | None) -> bool:
    source = source.strip().strip("`").strip()
    if not source:
        return False
    if _URL.search(source) or _INFERENCE.search(source):
        return True
    if match := _TAGGED.search(source):
        kind, value = match.group(1), match.group(2).rstrip(".,;:")
        if kind == "mem":
            return bool(value)
        if kind == "exp":
            return known_sources is None or value in known_sources or f"exp:{value}" in known_sources
        if kind == "file":
            return roots is None or _path_exists(value, roots)
    return _path_exists(source, roots or [])


def _path_exists(path: str, roots: list[Path]) -> bool:
    candidate = Path(re.sub(r":L\d+(?:-L\d+)?$", "", path))
    return candidate.exists() or any((root / candidate).exists() for root in roots)


_SMOKE_LINE = re.compile(r"^\s*(?:[-*]\s*)?`?SMOKE_CMD:\s*([^`\n]+)", re.M)


def _smoke_command(impl_md: str, files: list[Path], workdir: Path) -> list[str] | None:
    match = _SMOKE_LINE.search(impl_md)
    if match:
        argv = shlex.split(match.group(1).strip())
        if argv and argv[0] in {"python", "python3", "py"}:
            argv[0] = sys.executable
        return argv
    if any(p.name.startswith("test_") and p.suffix == ".py" for p in files):
        return [sys.executable, "-m", "unittest", "discover", "-s", str(workdir)]
    return None

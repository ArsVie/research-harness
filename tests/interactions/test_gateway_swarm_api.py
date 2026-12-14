"""Wave 1 swarm/API interaction tests for the Harness FastAPI Gateway.

Every test runs a plain ``asyncio.run(scenario())`` loop (no pytest-asyncio) and
closes the orchestrators in a ``finally`` block so Windows file handles are
released, mirroring ``test_gateway_openwebui.py``.

These tests exercise the contracts in SPEC.md section 1.2/1.4:

* ``/props`` + ``/v1/streams/lookup`` shims
* redacted config/state and config propagation to local/ollama slots
* zero-mode ``POST /api/turn`` + expanded ``GET /api/state``
* thread steer/resume/kill, approve/decline, archived-run read parity
* board traversal guards and ``_frame`` / Open WebUI compatibility
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from harness.config import Settings
from harness.gateway.app import _frame, create_app
from harness.runtime.factory import FakeSession
from harness.runtime.protocol import ToolCall

CANONICAL_ARTIFACTS = {
    "plan.md",
    "prd.md",
    "spec.md",
    "prd_spec.md",
    "implementation.md",
    "qa.md",
}

TIERS = ("fast", "balanced", "deep")


def _tools(*calls: dict) -> list[ToolCall]:
    return [ToolCall(c["tool"], c.get("args") or {}) for c in calls]


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "provider": "fake",
        "runs_dir": str(tmp_path / "runs"),
        "memory_db": str(tmp_path / "memory.db"),
        "enable_web_search": False,
        "enable_friction_audit": False,
        "max_reruns": 0,
    }
    values.update(overrides)
    return Settings(**values)


def _make_responder():
    """Stateful scripted pipeline, fresh for each session/run."""
    steps = {"n": 0}
    role_calls: dict[str, int] = {}

    def responder(_prompt: str, _steers: list[str], role: str):
        if role == "orchestrator":
            steps["n"] += 1
            step = steps["n"]
            if step == 1:
                return _tools(
                    {
                        "tool": "tasks",
                        "args": {
                            "action": "create",
                            "title": "Plan app",
                            "stage": "planning",
                            "owner": "plan_recon",
                        },
                    },
                    {
                        "tool": "spawn_expert",
                        "args": {
                            "role": "research",
                            "name": "plan_recon",
                            "brief": "Plan",
                        },
                    },
                )
            if step == 2:
                return _tools(
                    {
                        "tool": "write",
                        "args": {
                            "target": "board/planning/notes",
                            "content": "Scout notes.",
                        },
                    },
                    {
                        "tool": "write",
                        "args": {
                            "target": "artifact/planning",
                            "content": "## Plan\nPIVOTAL: Build app.py -> workdir",
                        },
                    },
                )
            if step == 3:
                return _tools(
                    {"tool": "audit_stage", "args": {"stage": "planning"}},
                    {
                        "tool": "spawn_expert",
                        "args": {
                            "role": "prd_spec",
                            "name": "prd_spec",
                            "brief": "PRD and spike",
                        },
                    },
                )
            if step == 4:
                return _tools(
                    {"tool": "write", "args": {"target": "artifact/prd", "content": "## PRD\nBuild app.py"}},
                    {"tool": "write", "args": {"target": "artifact/spec", "content": "## Spec\nUse app.py"}},
                )
            if step == 5:
                return _tools(
                    {"tool": "audit_stage", "args": {"stage": "prd"}},
                    {"tool": "audit_stage", "args": {"stage": "spec"}},
                )
            if step == 6:
                return _tools(
                    {
                        "tool": "spawn_expert",
                        "args": {
                            "role": "implementation",
                            "name": "impl_engine",
                            "owned_files": ["app.py"],
                            "brief": "Implement app.py",
                        },
                    },
                )
            if step == 7:
                return _tools(
                    {
                        "tool": "write",
                        "args": {
                            "target": "artifact/implementation",
                            "content": "Built app.py.\nSMOKE_CMD: python app.py",
                        },
                    }
                )
            if step == 8:
                return _tools(
                    {"tool": "audit_stage", "args": {"stage": "implementation"}},
                    {"tool": "run", "args": {"action": "snapshot", "reason": "v1"}},
                )
            return "Done: app.py is ready."
        if role == "research":
            n = role_calls.get("research", 0)
            role_calls["research"] = n + 1
            if n == 0:
                return _tools(
                    {
                        "tool": "board",
                        "args": {
                            "action": "write",
                            "stage": "planning",
                            "section": "recon",
                            "content": "Found requirements.",
                        },
                    }
                )
            return "Planning notes ready."
        if role == "prd_spec":
            n = role_calls.get("prd_spec", 0)
            role_calls["prd_spec"] = n + 1
            if n == 0:
                return _tools(
                    {
                        "tool": "run_spike",
                        "args": {
                            "id": "s1",
                            "hypothesis": "verify python",
                            "code": "import os; print(os.environ['HARNESS_CONFIG'])",
                            "inputs": {"x": 1},
                            "configs": [{"a": 1}, {"a": 2}],
                        },
                    }
                )
            return "PRD & Spec ready."
        if role == "implementation":
            if "## Tool Results" in _prompt:
                return "Wrote app.py."
            return _tools({"tool": "write", "args": {"path": "app.py", "content": "print('hello')"}})
        if role == "auditor":
            return "PASS"
        return "NONE"

    return responder


def _fake_factory(*_args: object, **kwargs: object) -> FakeSession:
    role = kwargs.get("role", "") or ""
    return FakeSession(
        _make_responder(),
        role=str(role),
        tools=kwargs.get("tools"),
        tool_handler=kwargs.get("tool_handler"),
    )


def _make_app(tmp_path: Path, **overrides: Any):
    return create_app(_settings(tmp_path, **overrides), session_factory=_fake_factory)


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        timeout=120.0,
    )


def _orchestrators(app) -> dict:
    found: dict = {}
    for route in app.routes:
        endpoint = getattr(route, "endpoint", None)
        for cell in getattr(endpoint, "__closure__", None) or ():
            try:
                value = cell.cell_contents
            except ValueError:
                continue
            if isinstance(value, dict):
                for key, item in value.items():
                    if hasattr(item, "close") and hasattr(item, "run_id"):
                        found[key] = item
    return found


def _close_all(app) -> None:
    for orch in list(_orchestrators(app).values()):
        try:
            orch.close()
        except Exception:
            pass


def _orch_for(app, run_id: str):
    for orch in _orchestrators(app).values():
        if getattr(orch, "run_id", "") == run_id:
            return orch
    return None


def _orch_settings(orch):
    for attr in ("settings", "config", "cfg", "s"):
        value = getattr(orch, attr, None)
        if value is not None and hasattr(value, "provider"):
            return value
    return None


def _payloads(body: str) -> list:
    out: list = []
    for block in body.split("\n\n"):
        block = block.strip()
        if not block.startswith("data: "):
            continue
        raw = block[len("data: "):]
        if raw == "[DONE]":
            out.append("[DONE]")
            continue
        out.append(json.loads(raw))
    return out


def _run_dir(tmp_path: Path, run_id: str) -> Path:
    return tmp_path / "runs" / run_id


def _run_id_from_disk(tmp_path: Path) -> str:
    runs = tmp_path / "runs"
    assert runs.is_dir(), "expected a runs directory on disk"
    entries = [p for p in runs.iterdir() if p.is_dir()]
    assert entries, "expected a run directory on disk"
    return entries[0].name


async def _wait_turn_end(
    client: httpx.AsyncClient, run_id: str, *, timeout: float = 60.0
) -> int:
    """Poll until the run has at least one ``turn/end``; return the count."""

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        resp = await client.get(f"/runs/{run_id}/events?follow=false")
        if resp.status_code == 200:
            count = sum(
                1
                for ev in _payloads(resp.text)
                if isinstance(ev, dict) and ev.get("kind") == "turn/end"
            )
            if count:
                return count
        await asyncio.sleep(0.02)
    raise AssertionError(f"run {run_id} did not reach turn/end before the deadline")


async def _start_run(
    client: httpx.AsyncClient,
    *,
    message: str = "Build a tiny notes app",
    roots: list[str] | None = None,
    new_run: bool = False,
    auto_rerun: bool | None = None,
    model: str | None = None,
    mode: str | None = None,
    friction_audit: bool | None = None,
    wait_done: bool = True,
) -> dict:
    body: dict[str, Any] = {"message": message, "new_run": new_run}
    if roots is not None:
        body["roots"] = roots
    if auto_rerun is not None:
        body["auto_rerun"] = auto_rerun
    if model is not None:
        body["model"] = model
    if mode is not None:
        body["mode"] = mode
    if friction_audit is not None:
        body["friction_audit"] = friction_audit
    resp = await client.post("/api/turn", json=body)
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload.get("ok") is True, payload
    assert isinstance(payload.get("run_id"), str) and payload["run_id"], payload
    if wait_done:
        await _wait_turn_end(client, payload["run_id"])
    return payload


async def _select_run(client: httpx.AsyncClient, run_id: str) -> None:
    resp = await client.post("/api/select-run", json={"run_id": run_id})
    if resp.status_code >= 400:
        resp = await client.post("/api/select-run", params={"run_id": run_id})
    assert resp.status_code == 200, resp.text


class _SseInbox:
    """Collect SSE data frames from a directly-invoked ASGI app."""

    def __init__(self) -> None:
        self.frames: asyncio.Queue[dict] = asyncio.Queue()
        self._buffer = ""

    async def send(self, message: dict) -> None:
        if message["type"] != "http.response.body":
            return
        self._buffer += message.get("body", b"").decode()
        while "\n\n" in self._buffer:
            block, self._buffer = self._buffer.split("\n\n", 1)
            for line in block.splitlines():
                if line.startswith("data: "):
                    with contextlib.suppress(json.JSONDecodeError):
                        await self.frames.put(json.loads(line[6:]))

    async def next(self, timeout: float = 5.0) -> dict:
        return await asyncio.wait_for(self.frames.get(), timeout)


async def _open_sse(app, path: str, query: bytes = b""):
    """Invoke an infinite SSE route directly; ASGITransport buffers whole bodies."""
    inbox = _SseInbox()

    async def receive() -> dict:
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query,
        "headers": [(b"host", b"test")],
        "server": ("test", 80),
        "client": ("test", 1),
        "root_path": "",
    }
    return asyncio.create_task(app(scope, receive, inbox.send)), inbox


def _thread_state(thread: Any) -> str:
    return str(getattr(thread, "state", "") or "")


def test_props_shim_and_streams_lookup(tmp_path: Path) -> None:
    app = _make_app(tmp_path)

    async def scenario() -> None:
        async with _client(app) as client:
            resp = await client.get("/props?autoload=false&model=harness-orchestrator")
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert "default_generation_settings" in body
            settings = body["default_generation_settings"]
            assert isinstance(settings["n_ctx"], int) and settings["n_ctx"] > 0
            assert isinstance(settings["id"], int)
            assert settings["params"]["stream"] is True
            assert isinstance(body["total_slots"], int) and body["total_slots"] >= 1
            assert isinstance(body["model_path"], str) and body["model_path"]
            assert body["role"] == "model"
            assert body["modalities"] == {
                "vision": False,
                "audio": False,
                "video": False,
            }
            efforts = body["chat_template_caps"]["reasoning_effort_levels"]
            assert isinstance(efforts, list)
            for expected in ("none", "minimal", "low", "medium", "high"):
                assert expected in efforts

            resp = await client.get("/v1/streams/lookup")
            assert resp.status_code == 200, resp.text
            payload = resp.json()
            if isinstance(payload, dict):
                assert payload.get("streams") == []
            else:
                assert payload == []

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)


def test_config_get_post_redacts_api_keys_and_updates_tiers(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        openai_api_key="sk-secret-123",
        local_api_key="loc-secret-456",
    )

    async def scenario() -> None:
        async with _client(app) as client:
            resp = await client.get("/api/config")
            assert resp.status_code == 200, resp.text
            cfg = resp.json()
            assert cfg.get("ok") is True
            config = cfg["config"]
            assert config.get("has_api_key") is True
            assert "sk-secret-123" not in resp.text
            assert "loc-secret-456" not in resp.text
            assert "openai_api_key" not in json.dumps(config)
            assert "local_api_key" not in json.dumps(config)

            state_resp = await client.get("/api/state")
            assert state_resp.status_code == 200, state_resp.text
            state = state_resp.json()
            assert state["config"].get("has_api_key") is True
            assert "sk-secret-123" not in state_resp.text
            assert "loc-secret-456" not in state_resp.text

            for bad in (
                {"thinking_effort": "turbo"},
                {"tier_efforts": {"fast": "turbo"}},
                {"role_tiers": {"orchestrator": "ultra"}},
                {"roots": "not-a-list"},
            ):
                bad_resp = await client.post("/api/config", json=bad)
                assert bad_resp.status_code == 422, (bad, bad_resp.text)

            update = {
                "provider": "openai",
                "base_url": "http://127.0.0.1:11434/v1",
                "api_key": "sk-new-key-789",
                "model": "gpt-test-model",
                "thinking_effort": "high",
                "role_tiers": {
                    "orchestrator": "deep",
                    "auditor": "balanced",
                    "prd_spec": "balanced",
                    "implementation": "deep",
                    "qa": "balanced",
                    "experiment": "fast",
                    "research": "balanced",
                },
                "tier_models": {
                    "fast": "model-fast",
                    "balanced": "model-balanced",
                    "deep": "model-deep",
                },
                "tier_efforts": {
                    "fast": "low",
                    "balanced": "medium",
                    "deep": "high",
                },
                "roots": ["src", "tests"],
                "auto_rerun": True,
            }
            resp = await client.post("/api/config", json=update)
            assert resp.status_code == 200, resp.text
            assert "sk-new-key-789" not in resp.text
            new_config = resp.json()["config"]
            assert new_config.get("has_api_key") is True
            assert new_config.get("thinking_effort") == "high"
            assert new_config.get("auto_rerun") is True
            for role, tier in update["role_tiers"].items():
                assert new_config["role_tiers"][role] == tier
            for tier in TIERS:
                assert new_config["tier_models"][tier] == (
                    f"{update['tier_models'][tier]}@{update['tier_efforts'][tier]}"
                )
                assert new_config["tier_efforts"][tier] == update["tier_efforts"][tier]
            assert new_config.get("roots") == ["src", "tests"]
            base = new_config.get("openai_base_url") or new_config.get("base_url")
            assert base == "http://127.0.0.1:11434/v1"

            orchs = _orchestrators(app)
            for slot in ("local", "ollama"):
                if slot not in orchs:
                    continue
                slot_settings = _orch_settings(orchs[slot])
                if slot_settings is None:
                    continue
                assert getattr(slot_settings, "auto_rerun", None) is True
                assert getattr(slot_settings, "thinking_effort", None) == "high"
                assert getattr(slot_settings, "role_tiers", {}).get(
                    "orchestrator"
                ) == "deep"

            stream_task, inbox = await _open_sse(app, "/api/stream", b"follow=true")
            try:
                snapshot = await inbox.next()
                assert isinstance(snapshot, dict)
                resp = await client.post(
                    "/api/config",
                    json={"auto_rerun": False, "api_key": "sk-broadcast-999"},
                )
                assert resp.status_code == 200, resp.text
                frames: list[dict] = []
                while True:
                    frame = await inbox.next()
                    frames.append(frame)
                    if frame.get("kind") == "config/updated":
                        break
            finally:
                stream_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, RuntimeError):
                    await stream_task
            body = json.dumps(frames)
            assert "sk-broadcast-999" not in body
            assert "sk-secret-123" not in body
            assert "loc-secret-456" not in body
            for block in frames:
                if isinstance(block, dict) and block.get("kind") == "config/updated":
                    assert "openai_api_key" not in json.dumps(block)
                    assert "local_api_key" not in json.dumps(block)

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)


def test_zero_mode_turn_new_run_and_expanded_state(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    roots_dir = tmp_path / "workspace"
    roots_dir.mkdir()

    async def scenario() -> None:
        async with _client(app) as client:
            first = await _start_run(client, roots=[str(roots_dir)], new_run=True)
            run_id = first["run_id"]
            assert "mode" in first

            state_resp = await client.get("/api/state")
            assert state_resp.status_code == 200, state_resp.text
            state = state_resp.json()
            assert state.get("ok") is True
            assert state["run_id"] == run_id
            assert state["is_archived"] is False
            assert isinstance(state["threads"], dict) and state["threads"]
            assert isinstance(state["tasks"], list) and state["tasks"]
            assert isinstance(state["board"], list) and state["board"]
            assert isinstance(state["stage_audits"], dict) and state["stage_audits"]
            assert isinstance(state["spikes"], list) and state["spikes"]
            assert state["config"].get("has_api_key") in (True, False)
            assert "openai_api_key" not in json.dumps(state["config"])
            assert "local_api_key" not in json.dumps(state["config"])

            art_resp = await client.get(f"/runs/{run_id}/artifacts")
            assert art_resp.status_code == 200, art_resp.text
            artifacts = art_resp.json()["artifacts"]
            assert isinstance(artifacts, dict)
            assert all(name.endswith(".md") for name in artifacts)
            assert set(artifacts).issubset(CANONICAL_ARTIFACTS)

            second = await _start_run(client, new_run=True)
            run2 = second["run_id"]
            assert run2 != run_id

            prior_dir = _run_dir(tmp_path, run_id)
            assert (prior_dir / "events.jsonl").is_file()
            assert _run_dir(tmp_path, run2).is_dir()

            await _select_run(client, run_id)
            archived = (await client.get("/api/state")).json()
            assert archived["run_id"] == run_id
            assert archived["is_archived"] is True

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)


def test_threads_steer_resume_kill_and_approve_decline(tmp_path: Path) -> None:
    app = _make_app(tmp_path)

    async def scenario() -> None:
        async with _client(app) as client:
            await _start_run(client)
            run_id = (await client.get("/api/state")).json()["run_id"]

            listing = await client.get(f"/runs/{run_id}/threads")
            assert listing.status_code == 200, listing.text
            threads = listing.json()["threads"]
            assert isinstance(threads, dict) and threads

            orch = _orch_for(app, run_id)
            assert orch is not None and getattr(orch, "team", None) is not None
            team_threads = orch.team.threads
            assert team_threads, "expected spawned expert threads"

            name = next(n for n in team_threads if n != "orchestrator")
            thread = team_threads[name]

            thread.state = "running"
            if getattr(thread, "session", None) is None:
                thread.session = FakeSession(role=str(getattr(thread, "role", "")))
            resp = await client.post(
                f"/runs/{run_id}/threads/{name}/steer",
                json={"message": "keep it minimal"},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json().get("ok") is True

            thread.state = "waiting"
            thread.session = FakeSession(
                _make_responder(),
                role=str(getattr(thread, "role", "")),
                tool_handler=orch.team._make_handler(thread),
            )
            stream_task, inbox = await _open_sse(app, "/api/stream", b"follow=true")
            try:
                snapshot = await inbox.next()
                assert isinstance(snapshot, dict)
                resp = await client.post(
                    f"/runs/{run_id}/threads/{name}/steer",
                    json={"message": "resume please"},
                )
                assert resp.status_code == 200, resp.text
                seen: list[dict] = []
                kinds: set[str] = set()
                while not {"thread/state", "chunk"} <= kinds:
                    frame = await inbox.next()
                    seen.append(frame)
                    kinds.add(str(frame.get("kind")))
            finally:
                stream_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, RuntimeError):
                    await stream_task
            assert any(frame.get("kind") == "thread/state" for frame in seen)
            assert any(
                frame.get("kind") == "chunk" and frame.get("agent") == name
                for frame in seen
            )

            stream_task, inbox = await _open_sse(app, "/api/stream", b"follow=true")
            try:
                snapshot = await inbox.next()
                assert isinstance(snapshot, dict)
                resp = await client.post(
                    f"/runs/{run_id}/threads/{name}/kill", json={}
                )
                assert resp.status_code in (200, 409), resp.text
                kill_frames: list[dict] = []
                while True:
                    frame = await inbox.next()
                    kill_frames.append(frame)
                    if frame.get("kind") == "thread/state":
                        break
            finally:
                stream_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, RuntimeError):
                    await stream_task
            assert any(frame.get("kind") == "thread/state" for frame in kill_frames)
            killed = await client.post(f"/runs/{run_id}/threads/{name}/kill", json={})
            assert killed.status_code in (200, 409)
            refreshed = (
                await client.get(f"/runs/{run_id}/threads?name={quote(name)}")
            ).json()
            assert refreshed["thread"]["state"] in ("killed", "failed")
            assert isinstance(refreshed.get("events"), list)
            assert isinstance(refreshed.get("messages"), list)

            steer_killed = await client.post(
                f"/runs/{run_id}/threads/{name}/steer",
                json={"message": "too late"},
            )
            assert steer_killed.status_code == 409, steer_killed.text

            orch_steer = await client.post(
                f"/runs/{run_id}/threads/orchestrator/steer",
                json={"message": "tighten the scope"},
            )
            assert orch_steer.status_code == 200, orch_steer.text

            orch_kill = await client.post(
                f"/runs/{run_id}/threads/orchestrator/kill", json={}
            )
            assert orch_kill.status_code == 409, orch_kill.text

            orch.pending_rerun = {
                "from": "qa",
                "fix_prompt": "resolve the failing check",
            }
            before_approve = sum(
                1
                for ev in _payloads(
                    (await client.get(f"/runs/{run_id}/events?follow=false")).text
                )
                if isinstance(ev, dict) and ev.get("kind") == "turn/end"
            )
            approved = await client.post(f"/runs/{run_id}/approve", json={})
            assert approved.status_code == 200, approved.text
            assert approved.json().get("ok") is True
            assert approved.json().get("run_id") == run_id
            dup = await client.post(f"/runs/{run_id}/approve", json={})
            assert dup.status_code == 200 and dup.json().get("ok") is False
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 30.0
            while loop.time() < deadline:
                after_approve = sum(
                    1
                    for ev in _payloads(
                        (await client.get(f"/runs/{run_id}/events?follow=false")).text
                    )
                    if isinstance(ev, dict) and ev.get("kind") == "turn/end"
                )
                if after_approve > before_approve:
                    break
                await asyncio.sleep(0.02)
            else:
                raise AssertionError("approve did not start a turn")

            orch.pending_rerun = {"from": "qa", "fix_prompt": "nope"}
            stream_task, inbox = await _open_sse(app, "/api/stream", b"follow=true")
            try:
                snapshot = await inbox.next()
                assert isinstance(snapshot, dict)
                resp = await client.post(f"/runs/{run_id}/decline", json={})
                assert resp.status_code == 200, resp.text
                decline_frames: list[dict] = []
                while True:
                    frame = await inbox.next()
                    decline_frames.append(frame)
                    if frame.get("kind") == "rerun/declined":
                        break
            finally:
                stream_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, RuntimeError):
                    await stream_task
            assert any(frame.get("kind") == "rerun/declined" for frame in decline_frames)
            declined = await client.post(f"/runs/{run_id}/decline", json={})
            assert declined.status_code == 200, declined.text
            assert getattr(orch, "pending_rerun", None) is None

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)


def test_board_read_and_path_traversal_guard(tmp_path: Path) -> None:
    app = _make_app(tmp_path)

    async def scenario() -> None:
        async with _client(app) as client:
            await _start_run(client)
            run_id = (await client.get("/api/state")).json()["run_id"]

            board_resp = await client.get(f"/runs/{run_id}/board")
            assert board_resp.status_code == 200, board_resp.text
            board = board_resp.json()
            assert board["run_id"] == run_id
            assert isinstance(board["sections"], list)
            assert board["sections"], "expected at least one board section"

            stage = board["sections"][0]["stage"]
            section = board["sections"][0]["section"]
            section_resp = await client.get(
                f"/runs/{run_id}/board/{quote(stage)}/{quote(section)}"
            )
            assert section_resp.status_code == 200, section_resp.text
            assert section_resp.headers["content-type"].startswith("text/markdown")
            assert section_resp.text

            missing = await client.get(
                f"/runs/{run_id}/board/{quote(stage)}/does-not-exist"
            )
            assert missing.status_code == 404

            encoded_traversals = [
                f"/runs/{run_id}/board/{quote(stage)}/%2e%2e%2fpyproject.toml",
                f"/runs/{run_id}/board/{quote(stage)}/..%2Fpyproject.toml",
                f"/runs/{run_id}/board/{quote(stage)}/%5c..%5cpyproject.toml",
                f"/runs/{run_id}/board/{quote(stage)}/C:%5cpyproject.toml",
                f"/runs/{run_id}/files/%2e%2e%2fpyproject.toml",
                f"/runs/{run_id}/files/..%2Fpyproject.toml",
                f"/runs/{run_id}/files/%5c..%5cpyproject.toml",
                f"/runs/{run_id}/files/C:%5cpyproject.toml",
            ]
            for path in encoded_traversals:
                resp = await client.get(path)
                assert resp.status_code == 403, (path, resp.status_code, resp.text)

            unencoded_traversals = [
                f"/runs/{run_id}/files/../pyproject.toml",
                f"/runs/{run_id}/files/../../pyproject.toml",
                f"/runs/{run_id}/files/../../../pyproject.toml",
                f"/runs/{run_id}/board/{quote(stage)}/../../pyproject.toml",
            ]
            for path in unencoded_traversals:
                resp = await client.get(path)
                assert resp.status_code in (403, 404), (
                    path,
                    resp.status_code,
                    resp.text,
                )
                assert resp.status_code != 200

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)


async def _assert_archived_read_parity(
    client: httpx.AsyncClient, tmp_path: Path, run_id: str
) -> None:
    failures: list[tuple[str, int, str]] = []

    async def get(path: str) -> httpx.Response:
        resp = await client.get(path)
        if resp.status_code == 404:
            failures.append((path, resp.status_code, resp.text))
        return resp

    threads_resp = await get(f"/runs/{run_id}/threads")
    assert threads_resp.status_code == 200, threads_resp.text
    threads_body = threads_resp.json()
    assert threads_body["is_archived"] is True
    assert isinstance(threads_body["threads"], dict) and threads_body["threads"]
    thread_name = next(iter(threads_body["threads"]))

    tasks_resp = await get(f"/runs/{run_id}/tasks")
    assert tasks_resp.status_code == 200, tasks_resp.text
    assert tasks_resp.json()["is_archived"] is True
    assert isinstance(tasks_resp.json()["tasks"], list)

    board_resp = await get(f"/runs/{run_id}/board")
    assert board_resp.status_code == 200, board_resp.text
    sections = board_resp.json()["sections"]
    assert isinstance(sections, list) and sections
    for item in sections:
        section_resp = await get(
            f"/runs/{run_id}/board/{quote(item['stage'])}/{quote(item['section'])}"
        )
        assert section_resp.status_code == 200, section_resp.text
        assert section_resp.headers["content-type"].startswith("text/markdown")

    artifacts_resp = await get(f"/runs/{run_id}/artifacts")
    assert artifacts_resp.status_code == 200, artifacts_resp.text
    artifacts_body = artifacts_resp.json()
    artifacts = artifacts_body["artifacts"]
    assert isinstance(artifacts, dict) and artifacts
    assert set(artifacts).issubset(CANONICAL_ARTIFACTS)
    assert isinstance(artifacts_body.get("files"), list)

    workdir = _run_dir(tmp_path, run_id) / "workdir"
    if workdir.is_dir():
        work_files = [p for p in workdir.rglob("*") if p.is_file()]
        assert work_files, "expected workdir files for the completed run"
        for path in work_files[:3]:
            rel = path.relative_to(workdir).as_posix()
            file_resp = await get(f"/runs/{run_id}/files/{quote(rel)}")
            assert file_resp.status_code == 200, file_resp.text

    for suffix in ("snapshots", "diff", "spikes", "metrics", "tracebacks"):
        resp = await get(f"/runs/{run_id}/{suffix}")
        assert resp.status_code == 200, (suffix, resp.text)

    events_resp = await get(f"/runs/{run_id}/events?follow=false")
    assert events_resp.status_code == 200, events_resp.text
    assert events_resp.headers["content-type"].startswith("text/event-stream")
    events = _payloads(events_resp.text)
    assert events, "expected stored events for the archived run"
    assert all(isinstance(ev, dict) for ev in events)

    assert not failures, failures

    archived_posts = [
        ("auto", {}),
        ("approve", {}),
        ("decline", {}),
        ("rollback", {}),
        ("abort", {}),
        (f"threads/{quote(thread_name)}/steer", {"message": "too late"}),
        (f"threads/{quote(thread_name)}/kill", {}),
    ]
    for path, body in archived_posts:
        resp = await client.post(f"/runs/{run_id}/{path}", json=body)
        assert resp.status_code == 409, (path, resp.status_code, resp.text)

    friction_resp = await client.post(f"/runs/{run_id}/friction", json={})
    assert friction_resp.status_code == 200, friction_resp.text
    assert friction_resp.json().get("run_id") == run_id


def test_archived_run_full_read_parity(tmp_path: Path) -> None:
    app1 = _make_app(tmp_path)
    app2 = None

    async def scenario() -> None:
        nonlocal app2

        async with _client(app1) as client:
            first = await _start_run(client)
            run_id = first["run_id"]

            state = (await client.get("/api/state")).json()
            assert state["run_id"] == run_id
            assert (await client.get(f"/runs/{run_id}/board")).status_code == 200
            assert (
                await client.get(f"/runs/{run_id}/artifacts")
            ).status_code == 200

            second = await _start_run(client, new_run=True)
            assert second["run_id"] != run_id

            await _select_run(client, run_id)
            archived_state = (await client.get("/api/state")).json()
            assert archived_state["is_archived"] is True
            assert archived_state["run_id"] == run_id

            await _assert_archived_read_parity(client, tmp_path, run_id)

        app2 = _make_app(tmp_path)
        async with _client(app2) as client:
            await _select_run(client, run_id)
            state = (await client.get("/api/state")).json()
            assert state["run_id"] == run_id
            assert state["is_archived"] is True
            await _assert_archived_read_parity(client, tmp_path, run_id)

    try:
        asyncio.run(scenario())
    finally:
        if app2 is not None:
            _close_all(app2)
        _close_all(app1)


def test_frame_formats_swarm_events_and_openwebui_compat(tmp_path: Path) -> None:
    thread_frame = _frame(
        {
            "kind": "thread/state",
            "agent": "dev",
            "phase": "implementation",
            "data": {
                "name": "dev",
                "role": "implementer",
                "tier": "balanced",
                "state": "running",
            },
        }
    )
    assert "_thread:_" in thread_frame
    assert "`dev`" in thread_frame
    assert "**running**" in thread_frame

    create_frame = _frame(
        {
            "kind": "task/create",
            "data": {"id": "T1", "stage": "implementation", "title": "Add notes API"},
        }
    )
    assert "_task:_" in create_frame
    assert "`T1`" in create_frame
    assert "implementation" in create_frame
    assert "Add notes API" in create_frame

    update_frame = _frame(
        {
            "kind": "task/update",
            "data": {"id": "T1", "status": "done", "notes": "tests pass"},
        }
    )
    assert "_task:_" in update_frame
    assert "**done**" in update_frame
    assert "(tests pass)" in update_frame

    board_frame = _frame(
        {
            "kind": "board/write",
            "data": {"stage": "qa", "section": "results", "chars": 321},
        }
    )
    assert "_board:_" in board_frame
    assert "qa/results" in board_frame
    assert "321" in board_frame

    pass_frame = _frame(
        {
            "kind": "stage/audit",
            "phase": "qa",
            "data": {"stage": "qa", "ok": True, "deterministic_ok": True},
        }
    )
    assert "_stage audit:_" in pass_frame
    assert "**PASS**" in pass_frame
    assert "det=ok" in pass_frame

    block_frame = _frame(
        {
            "kind": "stage/audit",
            "phase": "qa",
            "data": {"stage": "qa", "ok": False, "deterministic_ok": False},
        }
    )
    assert "**BLOCK**" in block_frame
    assert "det=fail" in block_frame

    app = _make_app(
        tmp_path,
        openai_api_key="sk-frame-secret",
        local_api_key="loc-frame-secret",
    )

    async def scenario() -> None:
        async with _client(app) as client:
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "harness-orchestrator",
                    "stream": True,
                    "messages": [
                        {"role": "user", "content": "Build a tiny notes app"}
                    ],
                },
            ) as resp:
                assert resp.status_code == 200, resp.text
                assert resp.headers["content-type"].startswith("text/event-stream")
                body = "".join([chunk async for chunk in resp.aiter_text()])

            assert body.rstrip().endswith("data: [DONE]")
            payloads = _payloads(body)
            assert payloads[-1] == "[DONE]"
            chunks = payloads[:-1]
            assert chunks, "expected streamed chunks"
            text = ""
            for chunk in chunks:
                assert chunk["object"] == "chat.completion.chunk"
                choice = chunk["choices"][0]
                assert choice["index"] == 0
                text += choice["delta"].get("content", "")
            assert text.strip()
            assert "sk-frame-secret" not in body
            assert "loc-frame-secret" not in body

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)

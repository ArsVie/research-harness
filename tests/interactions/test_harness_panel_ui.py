"""User-interaction tests: Harness Panel, gateway live sync, steering, Open WebUI pipe.

Every scenario runs through a plain ``asyncio.run(...)`` loop and closes the
orchestrators in ``finally`` so Windows file handles are released.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import re
import types
from pathlib import Path

import httpx

from harness.config import Settings
from harness.gateway.app import create_app
from harness.runtime.factory import FakeSession
from harness.runtime.protocol import ToolCall

ROOT = Path(__file__).resolve().parents[2]


def _tools(*calls: dict) -> list[ToolCall]:
    return [ToolCall(c["tool"], c.get("args") or {}) for c in calls]


def _make_responder():
    """Stateful scripted Orchestrator driving planning -> implementation -> audit."""
    steps = {"n": 0}

    def responder(_prompt: str, _steers: list[str], role: str):
        if role == "orchestrator":
            steps["n"] += 1
            step = steps["n"]
            if step == 1:
                return _tools(
                    {
                        "tool": "spawn_expert",
                        "args": {"role": "research", "name": "research", "brief": "Plan"},
                    }
                )
            if step == 2:
                return _tools(
                    {
                        "tool": "write",
                        "args": {"target": "artifact/planning", "content": "## Plan\nUse app.py."},
                    }
                )
            if step == 3:
                return _tools(
                    {"tool": "audit_stage", "args": {"stage": "planning"}},
                    {
                        "tool": "spawn_expert",
                        "args": {
                            "role": "implementation",
                            "name": "implementation",
                            "brief": "Implement app.py",
                        },
                    },
                )
            if step == 4:
                return _tools(
                    {
                        "tool": "write",
                        "args": {
                            "target": "artifact/implementation",
                            "content": "Built app.py.\nSMOKE_CMD: python app.py",
                        },
                    }
                )
            if step == 5:
                return _tools({"tool": "audit_stage", "args": {"stage": "implementation"}})
            return "Done: app.py is ready."
        if role == "research":
            return "## Plan\nUse app.py."
        if role == "implementation":
            if "## Tool Results" in _prompt:
                return "Implemented app.py with 40 steps cleanly and verified output."
            body = "\n".join(f"print('step {i}')" for i in range(40))
            return (
                "Building app.py step by step and streaming progress across forty lines.\n",
                _tools({"tool": "write", "args": {"path": "app.py", "content": body}}),
            )
        if role == "auditor":
            return "PASS"
        return "NONE"

    return responder


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        provider="fake",
        runs_dir=str(tmp_path / "runs"),
        memory_db=str(tmp_path / "memory.db"),
        enable_web_search=False,
        enable_friction_audit=False,
        enforce_stages=False,
        max_reruns=0,
    )


def _make_app(tmp_path: Path, *, delay: float = 0.0):
    responder = _make_responder()

    def factory(*_args: object, **kwargs: object) -> FakeSession:
        return FakeSession(
            responder,
            role=str(kwargs.get("role") or ""),
            delay=delay,
            tools=kwargs.get("tools"),
            tool_handler=kwargs.get("tool_handler"),
        )

    return create_app(_settings(tmp_path), session_factory=factory)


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
        with contextlib.suppress(Exception):
            orch.close()


def _payloads(body: str) -> list[dict]:
    out: list[dict] = []
    for block in body.split("\n\n"):
        block = block.strip()
        if block.startswith("data: "):
            with contextlib.suppress(json.JSONDecodeError):
                out.append(json.loads(block[6:]))
    return out


async def _wait(check, timeout: float = 10.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        value = await check()
        if value:
            return value
        await asyncio.sleep(0.02)
    raise AssertionError("condition was not met before the deadline")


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


def test_webui_dist_serves_spa_and_has_no_raw_html_xss(tmp_path: Path) -> None:
    app = _make_app(tmp_path)

    async def scenario() -> None:
        async with _client(app) as client:
            index = await client.get("/")
            assert index.status_code == 200
            assert index.headers["content-type"].startswith("text/html")
            dist_index = ROOT / "src" / "harness" / "ui" / "dist" / "index.html"
            assert dist_index.is_file()
            assert index.content == dist_index.read_bytes()
            assert "./_app/" in index.text

            assets = sorted(
                set(
                    re.findall(
                        r'["\'](\./_app/[^"\']+\.(?:js|css))["\']',
                        index.text,
                    )
                )
            )
            assert assets
            for asset in assets:
                served = await client.get(asset[1:])
                assert served.status_code == 200, asset

            for path in ("/ui/secret.py", "/_app/../pyproject.toml"):
                escaped = await client.get(path)
                assert escaped.status_code in (403, 404), path

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)

    sources = [
        path
        for path in (ROOT / "webui" / "src" / "lib" / "components" / "app" / "swarm").rglob("*.svelte")
        if path.is_file()
    ]
    sources += [
        path
        for path in (ROOT / "webui" / "src" / "lib" / "components" / "app" / "swarm").rglob("*.ts")
        if path.is_file()
    ]
    sources += sorted(
        (ROOT / "webui" / "src" / "lib" / "stores").glob("swarm*.ts")
    )
    assert sources
    for source in sources:
        text = source.read_text(encoding="utf-8")
        assert "{@html" not in text, source
        assert ".innerHTML" not in text, source


def test_panel_api_turn_live_sync_and_file_viewer(tmp_path: Path) -> None:
    app = _make_app(tmp_path)

    async def scenario() -> None:
        async with _client(app) as client:
            resp = await client.post(
                "/api/turn", json={"message": "Build a tiny app"}
            )
            assert resp.status_code == 200, resp.text
            run_id = resp.json()["run_id"]
            assert run_id

            async def app_file():
                got = await client.get(f"/runs/{run_id}/files/app.py")
                return got if got.status_code == 200 else None

            generated = await _wait(app_file)
            assert "print('step 0')" in generated.text

            async def finished():
                body = await client.get(f"/runs/{run_id}/events?follow=false")
                return "turn/end" in {e["kind"] for e in _payloads(body.text)}

            await _wait(finished)

            state = (await client.get("/api/state")).json()
            assert state["run_id"] == run_id
            roster = {row["name"]: row for row in state["roster"]}
            assert roster["prd_spec"]["parallel_allowed"] is False
            assert "research" in roster

            snap = await client.get("/api/stream?follow=false")
            assert snap.status_code == 200
            assert snap.headers["content-type"].startswith("text/event-stream")
            frames = _payloads(snap.text)
            assert frames[0]["kind"] == "snapshot"
            assert frames[0]["state"]["run_id"] == run_id
            assert frames[0]["events"]

            escaped = await client.get(f"/runs/{run_id}/files/../../pyproject.toml")
            assert escaped.status_code in (403, 404)

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)


def test_openwebui_chat_syncs_into_panel_stream_and_live_steers(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path, delay=0.04)

    async def scenario() -> None:
        async with _client(app) as client:
            stream, inbox = await _open_sse(app, "/api/stream", b"follow=true")
            try:
                first = await inbox.next()
                assert first["kind"] == "snapshot"

                async def chat() -> str:
                    payload = {
                        "model": "harness-orchestrator",
                        "stream": True,
                        "messages": [{"role": "user", "content": "Build a tiny app"}],
                    }
                    async with client.stream(
                        "POST", "/v1/chat/completions", json=payload
                    ) as response:
                        assert response.status_code == 200
                        return "".join([c async for c in response.aiter_text()])

                chat_task = asyncio.create_task(chat())
                try:
                    async def implementation_live() -> str:
                        state = (await client.get("/api/state")).json()
                        if "implementation" in state["state"]["active_agents"]:
                            return state["run_id"]
                        return ""

                    run_id = await _wait(implementation_live)
                    steered = await client.post(
                        f"/runs/{run_id}/steer",
                        json={"target": "active", "message": "keep it tiny"},
                    )
                    assert steered.status_code == 200, steered.text
                    assert steered.json()["delivered"] == "live"

                    seen: list[dict] = []
                    while not any(
                        ev.get("kind") == "steer"
                        and ev.get("data", {}).get("delivered") == "live"
                        for ev in seen
                    ):
                        seen.append(await inbox.next())
                    assert any(ev.get("kind") == "run/active" for ev in seen)

                    state = (await client.get("/api/state")).json()
                    assert state["run_id"] == run_id
                    assert state["state"]["steers"] >= 1
                finally:
                    await chat_task
            finally:
                stream.cancel()
                with contextlib.suppress(asyncio.CancelledError, RuntimeError):
                    await stream

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)


def test_openwebui_pipe_emits_phase_and_expert_status(tmp_path: Path) -> None:
    app = _make_app(tmp_path)

    async def scenario() -> None:
        path = ROOT / "openwebui" / "harness_pipe.py"
        spec = importlib.util.spec_from_file_location("harness_pipe_probe", path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        class GatewayClient:
            def __init__(self, **_kwargs: object) -> None:
                self.client = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://test",
                    timeout=120.0,
                )

            async def __aenter__(self):
                await self.client.__aenter__()
                return self

            async def __aexit__(self, *exc):
                return await self.client.__aexit__(*exc)

            def stream(self, method: str, url: str, **kwargs: object):
                return self.client.stream(method, url, **kwargs)

        module.httpx = types.SimpleNamespace(AsyncClient=GatewayClient)
        pipe = module.Pipe()
        assert {p["id"] for p in pipe.pipes()} == {"harness", "harness-local"}

        emitted: list[dict] = []

        async def emit(event: dict) -> None:
            emitted.append(event)

        body = {
            "model": "harness",
            "messages": [{"role": "user", "content": "Build a tiny app"}],
        }
        text = "".join(
            [piece async for piece in pipe.pipe(body, __event_emitter__=emit)]
        )
        assert "[Harness Panel](" in text
        assert pipe.valves.panel in text
        statuses = [
            e["data"]["description"] for e in emitted if e.get("type") == "status"
        ]
        assert any(s.startswith("phase") for s in statuses)
        assert any(s.startswith("expert") for s in statuses)
        assert any(
            e["data"].get("done") for e in emitted if e.get("type") == "status"
        )

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)


def test_panel_approve_rerun_auto_toggle_snapshots_diff_rollback_and_select_run(
    tmp_path: Path,
) -> None:
    implement_calls = {"n": 0}
    auditor_calls = {"n": 0}
    orch_steps = {"n": 0}

    def responder(_prompt: str, _steers: list[str], role: str):
        if role == "orchestrator":
            orch_steps["n"] += 1
            step = orch_steps["n"]
            if step == 1:
                return _tools(
                    {
                        "tool": "spawn_expert",
                        "args": {
                            "role": "implementation",
                            "name": "implementation",
                            "brief": "Implement app.py",
                        },
                    }
                )
            if step == 2:
                return _tools(
                    {
                        "tool": "write",
                        "args": {
                            "target": "artifact/implementation",
                            "content": "Built app.py.\nSMOKE_CMD: python app.py",
                        },
                    }
                )
            if step == 3:
                return _tools({"tool": "audit_stage", "args": {"stage": "implementation"}})
            if step == 4:
                return _tools({"tool": "run", "args": {"action": "snapshot", "reason": "before fix"}})
            if step == 5:
                return "Pending approval to fix app.py."
            if step == 6:
                return _tools(
                    {
                        "tool": "expert",
                        "args": {"action": "message", "name": "implementation", "message": "print fixed"},
                    }
                )
            if step == 7:
                return _tools({"tool": "audit_stage", "args": {"stage": "implementation"}})
            if step == 8:
                return "Fixed app.py."
            if step == 9:
                return _tools(
                    {"tool": "run", "args": {"action": "new", "prompt": "Build a second app"}}
                )
            return "Started a second run."
        if role == "implementation":
            if "## Tool Results" in _prompt:
                return "Wrote app.py."
            implement_calls["n"] += 1
            body = "print('v1')" if implement_calls["n"] == 1 else "print('fixed')"
            return _tools({"tool": "write", "args": {"path": "app.py", "content": body}})
        if role == "auditor":
            auditor_calls["n"] += 1
            if auditor_calls["n"] == 1:
                return (
                    "BLOCK | needs fixed output | "
                    "FIX: change print('v1') to print('fixed')"
                )
            return "PASS"
        return "NONE"

    settings = Settings(
        provider="fake",
        runs_dir=str(tmp_path / "runs"),
        memory_db=str(tmp_path / "memory.db"),
        enable_web_search=False,
        enable_friction_audit=False,
        enforce_stages=False,
        max_reruns=2,
        auto_rerun=False,
    )

    def factory(*_args: object, **kwargs: object) -> FakeSession:
        return FakeSession(
            responder,
            role=str(kwargs.get("role") or ""),
            tools=kwargs.get("tools"),
            tool_handler=kwargs.get("tool_handler"),
        )

    app = create_app(settings, session_factory=factory)

    async def scenario() -> None:
        async with _client(app) as client:
            async def events_of(run_id: str) -> list[dict]:
                body = await client.get(f"/runs/{run_id}/events?follow=false")
                return _payloads(body.text)

            async def turn_ended(run_id: str, count: int = 1) -> bool:
                events = await events_of(run_id)
                ends = [e for e in events if e.get("kind") == "turn/end"]
                return len(ends) >= count

            started = await client.post(
                "/api/turn", json={"message": "Build a tiny app"}
            )
            assert started.status_code == 200, started.text
            run_id = started.json()["run_id"]
            assert run_id
            await _wait(lambda: turn_ended(run_id))

            state = (await client.get("/api/state")).json()
            assert state["run_id"] == run_id
            pending = state["state"]["pending_rerun"]
            assert pending and pending["from"] == "implementation"

            enabled = await client.post(
                f"/runs/{run_id}/auto", json={"enabled": True}
            )
            assert enabled.status_code == 200, enabled.text
            assert enabled.json()["auto_rerun"] is True
            assert (await client.get("/api/state")).json()["auto_rerun"] is True

            disabled = await client.post(
                f"/runs/{run_id}/auto", json={"enabled": False}
            )
            assert disabled.status_code == 200, disabled.text
            assert disabled.json()["auto_rerun"] is False
            assert (await client.get("/api/state")).json()["auto_rerun"] is False

            approved = await client.post(
                f"/runs/{run_id}/approve", json={"note": "fix syntax"}
            )
            assert approved.status_code == 200, approved.text
            assert approved.json()["ok"] is True

            async def approved_rerun_finished() -> bool:
                state = (await client.get("/api/state")).json()
                current = await client.get(f"/runs/{run_id}/files/app.py")
                return (
                    state["state"]["pending_rerun"] is None
                    and current.status_code == 200
                    and "print('fixed')" in current.text
                    and await turn_ended(run_id, 2)
                )

            await _wait(approved_rerun_finished, timeout=15.0)

            snapshots = (await client.get(f"/runs/{run_id}/snapshots")).json()
            assert any(
                snapshot["version"] == "v1" for snapshot in snapshots["snapshots"]
            )

            diff = await client.get(
                f"/runs/{run_id}/diff", params={"version": "v1"}
            )
            assert diff.status_code == 200, diff.text
            assert "app.py" in diff.text
            assert "print('fixed')" in diff.text

            rolled_back = await client.post(
                f"/runs/{run_id}/rollback", json={"version": "v1"}
            )
            assert rolled_back.status_code == 200, rolled_back.text
            assert rolled_back.json()["ok"] is True
            restored = await client.get(f"/runs/{run_id}/files/app.py")
            assert restored.status_code == 200, restored.text
            assert "print('v1')" in restored.text

            second = await client.post(
                "/api/turn", json={"message": "Build a second app"}
            )
            assert second.status_code == 200, second.text

            async def another_run() -> str:
                active = (await client.get("/api/state")).json()
                others = [r for r in active["runs"] if r != run_id]
                return others[0] if others else ""

            second_run = await _wait(another_run, timeout=15.0)
            assert second_run and second_run != run_id

            selected = await client.post(
                "/api/select-run", json={"run_id": run_id}
            )
            assert selected.status_code == 200, selected.text
            assert selected.json()["run_id"] == run_id
            active = (await client.get("/api/state")).json()
            assert active["run_id"] == run_id
            assert run_id in active["runs"] and second_run in active["runs"]

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)


def test_qa_validation_auto_retry_and_visible_warning(tmp_path: Path) -> None:
    q1 = "What is broken?"
    q2 = "What cannot be checked?"
    steps = {"n": 0}

    def responder(_prompt: str, _steers: list[str], role: str):
        if role == "orchestrator":
            steps["n"] += 1
            step = steps["n"]
            if step == 1:
                return _tools(
                    {
                        "tool": "spawn_expert",
                        "args": {
                            "role": "implementation",
                            "name": "implementation",
                            "brief": "Implement app.py",
                        },
                    }
                )
            if step == 2:
                return _tools(
                    {
                        "tool": "write",
                        "args": {
                            "target": "artifact/implementation",
                            "content": "Built app.py.\nSMOKE_CMD: python app.py",
                        },
                    }
                )
            if step == 3:
                return _tools({"tool": "audit_stage", "args": {"stage": "implementation"}})
            if step == 4:
                return "Built app.py."
            if step == 5:
                return "Implemented in ghost.py"
            if step == 6:
                return "Implemented in app.py"
            return "I cannot check files"
        if role == "implementation":
            if "## Tool Results" in _prompt:
                return "Wrote app.py."
            return _tools({"tool": "write", "args": {"path": "app.py", "content": "print('ok')"}})
        if role == "auditor":
            return "PASS"
        return "NONE"

    settings = Settings(
        provider="fake",
        runs_dir=str(tmp_path / "runs"),
        memory_db=str(tmp_path / "memory.db"),
        enable_web_search=False,
        enable_friction_audit=False,
        enforce_stages=False,
        max_reruns=0,
        auto_rerun=False,
    )

    def factory(*_args: object, **kwargs: object) -> FakeSession:
        return FakeSession(
            responder,
            role=str(kwargs.get("role") or ""),
            tools=kwargs.get("tools"),
            tool_handler=kwargs.get("tool_handler"),
        )

    app = create_app(settings, session_factory=factory)

    async def scenario() -> None:
        async with _client(app) as client:
            async def events_of(run_id: str) -> list[dict]:
                body = await client.get(f"/runs/{run_id}/events?follow=false")
                return _payloads(body.text)

            async def question_finished(
                run_id: str, question: str, turn_count: int
            ) -> bool:
                events = await events_of(run_id)
                ends = [e for e in events if e.get("kind") == "turn/end"]
                validations = [
                    e
                    for e in events
                    if e.get("kind") == "response/validation"
                    and (e.get("data") or {}).get("question") == question
                ]
                return (
                    len(ends) >= turn_count
                    and len(validations) >= 2
                    and validations[-1]["data"].get("attempt") == 2
                )

            async def turn_ended(run_id: str) -> bool:
                events = await events_of(run_id)
                return any(e.get("kind") == "turn/end" for e in events)

            started = await client.post(
                "/api/turn", json={"message": "Build a tiny app"}
            )
            assert started.status_code == 200, started.text
            run_id = started.json()["run_id"]
            assert run_id
            await _wait(lambda: turn_ended(run_id))

            first = await client.post("/api/turn", json={"message": q1})
            assert first.status_code == 200, first.text
            assert first.json()["run_id"] == run_id
            await _wait(lambda: question_finished(run_id, q1, 2))

            events = await events_of(run_id)
            validations = [
                e
                for e in events
                if e.get("kind") == "response/validation"
                and (e.get("data") or {}).get("question") == q1
            ]
            assert [v["data"]["ok"] for v in validations] == [False, True]
            assert any(
                "cited nonexistent file: ghost.py" in v["data"].get("violations", [])
                for v in validations
                if not v["data"]["ok"]
            )
            q1_start = max(
                i
                for i, e in enumerate(events)
                if e.get("kind") == "turn/start"
                and (e.get("data") or {}).get("message") == q1
            )
            q1_chunks = "".join(
                e["data"].get("text", "")
                for e in events[q1_start:]
                if e.get("kind") == "chunk"
            )
            assert "Implemented in app.py" in q1_chunks
            assert "Response Validation Warning" not in q1_chunks

            second = await client.post("/api/turn", json={"message": q2})
            assert second.status_code == 200, second.text
            assert second.json()["run_id"] == run_id
            await _wait(lambda: question_finished(run_id, q2, 3))

            events = await events_of(run_id)
            validations = [
                e
                for e in events
                if e.get("kind") == "response/validation"
                and (e.get("data") or {}).get("question") == q2
            ]
            assert [v["data"]["ok"] for v in validations] == [False, False]
            assert all(
                "answer cites no artifact, source or file"
                in v["data"].get("violations", [])
                for v in validations
            )
            q2_start = max(
                i
                for i, e in enumerate(events)
                if e.get("kind") == "turn/start"
                and (e.get("data") or {}).get("message") == q2
            )
            q2_chunks = "".join(
                e["data"].get("text", "")
                for e in events[q2_start:]
                if e.get("kind") == "chunk"
            )
            assert "[Response Validation Warning:" in q2_chunks

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)

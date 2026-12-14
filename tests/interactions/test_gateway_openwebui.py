"""Open WebUI interaction tests for the Harness FastAPI Gateway.

Every test runs a plain asyncio.run(...) loop (no pytest-asyncio) and closes the
orchestrators in a finally block so Windows file handles are released.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx

from harness.config import Settings
from harness.gateway.app import create_app
from harness.runtime.factory import FakeSession


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        provider="fake",
        runs_dir=str(tmp_path / "runs"),
        memory_db=str(tmp_path / "memory.db"),
        enable_web_search=False,
        enable_friction_audit=False,
        max_reruns=0,
    )


def _fake_factory(*_args: object, **kwargs: object) -> FakeSession:
    role = kwargs.get("role", "") or ""
    return FakeSession(role=str(role))


def _make_app(tmp_path: Path):
    return create_app(_settings(tmp_path), session_factory=_fake_factory)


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


def _run_id_from_disk(tmp_path: Path) -> str:
    runs = tmp_path / "runs"
    assert runs.is_dir()
    entries = [p for p in runs.iterdir() if p.is_dir()]
    assert entries, "expected a run directory on disk"
    return entries[0].name


async def _start_run(client: httpx.AsyncClient) -> str:
    resp = await client.post(
        "/v1/chat/completions",
        json={
            "model": "harness-orchestrator",
            "stream": False,
            "messages": [{"role": "user", "content": "Build a tiny notes app"}],
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["object"] == "chat.completion"
    return ""


def test_models_lists_both_harness_models(tmp_path: Path) -> None:
    app = _make_app(tmp_path)

    async def scenario() -> None:
        async with _client(app) as client:
            resp = await client.get("/v1/models")
            assert resp.status_code == 200
            body = resp.json()
            assert body["object"] == "list"
            ids = {m["id"] for m in body["data"]}
            assert "harness-orchestrator" in ids
            assert "harness-orchestrator-local" in ids
            assert "harness-orchestrator-ollama" in ids
            for model in body["data"]:
                assert model["object"] == "model"
                assert model["owned_by"] == "research-harness"

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)


def test_streaming_chat_completions_sse(tmp_path: Path) -> None:
    app = _make_app(tmp_path)

    async def scenario() -> None:
        async with _client(app) as client:
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "harness-orchestrator",
                    "stream": True,
                    "messages": [{"role": "user", "content": "Build a tiny notes app"}],
                },
            ) as resp:
                assert resp.status_code == 200
                assert resp.headers["content-type"].startswith("text/event-stream")
                body = "".join([chunk async for chunk in resp.aiter_text()])

            assert body.rstrip().endswith("data: [DONE]")
            payloads = _payloads(body)
            assert payloads[-1] == "[DONE]"
            chunks = payloads[:-1]
            assert len(chunks) >= 2
            assert chunks[0]["object"] == "chat.completion.chunk"
            assert chunks[0]["model"] == "harness-orchestrator"
            assert chunks[0]["choices"][0]["delta"].get("role") == "assistant"
            text = ""
            for chunk in chunks:
                assert chunk["object"] == "chat.completion.chunk"
                assert isinstance(chunk["id"], str) and chunk["id"].startswith("chatcmpl-")
                assert isinstance(chunk["created"], int)
                choice = chunk["choices"][0]
                assert choice["index"] == 0
                assert "delta" in choice
                text += choice["delta"].get("content", "")
            assert text.strip(), "expected streamed assistant text"
            assert chunks[-1]["choices"][0]["finish_reason"] == "stop"

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)


def test_steer_slash_command_streams_confirmation(tmp_path: Path) -> None:
    app = _make_app(tmp_path)

    async def scenario() -> None:
        async with _client(app) as client:
            await _start_run(client)
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "harness-orchestrator",
                    "stream": True,
                    "messages": [
                        {"role": "user", "content": "/steer active keep it minimal"}
                    ],
                },
            ) as resp:
                assert resp.status_code == 200
                assert resp.headers["content-type"].startswith("text/event-stream")
                body = "".join([chunk async for chunk in resp.aiter_text()])

            assert body.rstrip().endswith("data: [DONE]")
            payloads = _payloads(body)
            assert payloads[-1] == "[DONE]"
            chunks = payloads[:-1]
            assert chunks[0]["choices"][0]["delta"].get("role") == "assistant"
            content = "".join(
                c["choices"][0]["delta"].get("content", "") for c in chunks
            )
            assert "steer → active" in content
            for chunk in chunks:
                assert chunk["object"] == "chat.completion.chunk"
            assert chunks[-1]["choices"][0]["finish_reason"] == "stop"

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)


def test_run_control_endpoints_on_real_run_id(tmp_path: Path) -> None:
    app = _make_app(tmp_path)

    async def scenario() -> None:
        async with _client(app) as client:
            await _start_run(client)

            run_id = _run_id_from_disk(tmp_path)
            assert run_id

            resp = await client.post(
                f"/runs/{run_id}/steer",
                json={"target": "active", "message": "tighten the scope"},
            )
            assert resp.status_code == 200, resp.text
            assert isinstance(resp.json(), dict)

            resp = await client.get(f"/runs/{run_id}/artifacts")
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert isinstance(body.get("artifacts"), dict)
            assert isinstance(body.get("files"), list)
            assert all(isinstance(name, str) for name in body["files"])

            resp = await client.get(f"/runs/{run_id}/metrics")
            assert resp.status_code == 200, resp.text
            assert isinstance(resp.json(), dict)

            resp = await client.get(f"/runs/{run_id}/tracebacks")
            assert resp.status_code == 200, resp.text
            assert isinstance(resp.json(), list)

            resp = await client.get(f"/runs/{run_id}/events?follow=false")
            assert resp.status_code == 200, resp.text
            assert resp.headers["content-type"].startswith("text/event-stream")
            events = _payloads(resp.text)
            assert events, "expected at least one stored event"
            assert all(isinstance(ev, dict) for ev in events)

            resp = await client.post(f"/runs/{run_id}/friction")
            assert resp.status_code == 200, resp.text
            assert isinstance(resp.json(), dict)

            resp = await client.post(f"/runs/{run_id}/abort", json={"target": "active"})
            assert resp.status_code == 200, resp.text
            assert isinstance(resp.json(), list)

    try:
        asyncio.run(scenario())
    finally:
        _close_all(app)

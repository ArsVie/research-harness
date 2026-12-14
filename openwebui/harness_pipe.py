"""Open WebUI Pipe -> Research Harness Gateway. Streams SSE; mirrors phase/expert as status."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator

import httpx
from pydantic import BaseModel

PHASE = re.compile(r"^##\s+(\S.*)$", re.M)
EXPERT = re.compile(r"^\*\*(\S.*?)\*\*\s*$", re.M)
LOCAL_MODEL = "harness-orchestrator-local"


class Pipe:
    class Valves(BaseModel):
        gateway: str = "http://127.0.0.1:8090"
        panel: str = "http://127.0.0.1:8090/"
        model: str = "harness-orchestrator"

    def __init__(self) -> None:
        self.valves = self.Valves()

    def pipes(self) -> list[dict[str, str]]:
        return [
            {"id": "harness", "name": "Research Harness Orchestrator (Pi RPC)"},
            {"id": "harness-local", "name": "Research Harness Orchestrator (Local MoE)"},
        ]

    async def pipe(
        self, body: dict, __event_emitter__=None, **_
    ) -> AsyncIterator[str]:
        async def status(description: str, done: bool = False) -> None:
            if __event_emitter__:
                await __event_emitter__(
                    {"type": "status", "data": {"description": description, "done": done}}
                )

        messages = body.get("messages") or []
        content = messages[-1].get("content") if messages else ""
        user = (
            content
            if isinstance(content, str)
            else "".join(part.get("text", "") for part in content or [])
        )
        payload = {
            "model": LOCAL_MODEL if "local" in str(body.get("model") or "") else self.valves.model,
            "stream": True,
            "messages": [{"role": "user", "content": user}],
        }
        await status("steer" if user.lstrip().startswith("/steer") else "dispatching")
        last_phase = last_expert = ""
        async with httpx.AsyncClient(timeout=None) as client:
            async with client.stream(
                "POST", f"{self.valves.gateway}/v1/chat/completions", json=payload
            ) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    if line[6:] == "[DONE]":
                        break
                    try:
                        text = json.loads(line[6:])["choices"][0]["delta"].get("content") or ""
                    except (ValueError, KeyError, IndexError):
                        continue
                    hit = PHASE.search(text)
                    if hit and hit.group(1) != last_phase:
                        last_phase = hit.group(1)
                        await status(f"phase · {last_phase}")
                    hit = EXPERT.search(text)
                    if hit and hit.group(1) != last_expert:
                        last_expert = hit.group(1)
                        await status(f"expert · {last_expert}")
                    if text:
                        yield text
        await status("complete", done=True)
        yield f"\n\n[Harness Panel]({self.valves.panel})"

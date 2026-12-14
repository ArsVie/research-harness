from __future__ import annotations

import asyncio
import itertools
import json
import os
import secrets
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from ..config import ModelSpec, Settings, resolve_model_spec, resolve_pi_paths
from .protocol import Delta, Reply, ToolHandler, ToolSpec

_LIMIT = 10 * 1024 * 1024
_STDERR_TAIL = 8000
_BRIDGE = Path(__file__).resolve().with_name("pi_bridge.ts")


class PiRPCSession:
    """Unified Pi RPC runtime supporting native tool calling and all providers."""

    def __init__(
        self,
        settings: Settings,
        *,
        model: str | None = None,
        system_prompt: str = "",
        cwd: Path | None = None,
        read_only: bool = False,
        no_tools: bool = False,
        role: str = "",
        spec: ModelSpec | None = None,
        tools: list[ToolSpec] | None = None,
        tool_handler: ToolHandler | None = None,
        exclude_tools: tuple[str, ...] = (),
        extra_builtins: tuple[str, ...] = (),
        owned_files: tuple[str, ...] = (),
        read_roots: tuple[Path, ...] = (),
        max_tool_calls: int = 0,
    ) -> None:
        self.settings = settings
        self.spec = spec or resolve_model_spec(settings, role=role, model=model)
        self.model = model or self.spec.pi_target
        self.system_prompt = system_prompt
        self.cwd = Path(cwd) if cwd else Path.cwd()
        self.read_only = read_only
        self.no_tools = no_tools
        self.role = role
        self.tools = list(tools or ())
        self.tool_handler = tool_handler
        self.exclude_tools = tuple(exclude_tools)
        self.extra_builtins = tuple(extra_builtins)
        self.owned_files = tuple(owned_files)
        self.read_roots = tuple(read_roots)
        self.max_tool_calls = int(max_tool_calls)
        self.last_reply: Reply | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._retrying: bool = False
        self._server: asyncio.AbstractServer | None = None
        self._closing = False
        self._bridge_url = ""
        self._bridge_token = ""
        self._tasks: list[asyncio.Task[None]] = []
        self._pending: dict[str, asyncio.Future[Any]] = {}
        self._ids = itertools.count(1)
        self._queue: asyncio.Queue[Delta | None] = asyncio.Queue()
        self._turn: asyncio.Future[None] | None = None
        self._final_text = ""
        self._stderr = ""

    async def stream_send(self, prompt: str) -> AsyncIterator[Delta]:
        await self._spawn()
        if self._turn is not None and not self._turn.done():
            await self.steer(prompt)
            return
        self._final_text = ""
        self._turn = asyncio.get_running_loop().create_future()
        deltas: list[Delta] = []
        await self._write(
            {"id": self._id("p"), "type": "prompt", "message": prompt, "streamingBehavior": "steer"}
        )
        while (delta := await self._queue.get()) is not None:
            deltas.append(delta)
            yield delta
        assert self._turn is not None
        await self._turn
        tool_calls = [
            {"name": d.name, "args": d.args}
            for d in deltas
            if d.kind == "tool_start" and d.name
        ]
        self.last_reply = Reply(
            text=self._final_text or "".join(d.text for d in deltas if d.kind == "text"),
            deltas=deltas,
            stats=await self.stats(),
            tool_calls=tool_calls,
        )

    async def steer(self, message: str) -> None:
        await self._command("steer", message=message)

    async def abort(self) -> None:
        await self._command("abort")

    async def stats(self) -> dict[str, Any]:
        data = await self._command("get_session_stats")
        return data if isinstance(data, dict) else {}

    async def aclose(self) -> None:
        self._closing = True
        proc, self._proc = self._proc, None
        server, self._server = self._server, None
        if proc is not None:
            for task in self._tasks:
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks = []
            if proc.stdin:
                proc.stdin.close()
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 3)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
        if server is not None:
            server.close()
            await server.wait_closed()

    def _id(self, prefix: str) -> str:
        return f"{prefix}{next(self._ids)}"

    async def _start_bridge_server(self) -> None:
        if self._server is not None or not (self.tools and self.tool_handler):
            return
        self._bridge_token = secrets.token_hex(16)
        self._server = await asyncio.start_server(self._handle_tool_http, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self._bridge_url = f"http://127.0.0.1:{port}/tool"

    async def _handle_tool_http(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            headers: dict[str, str] = {}
            for line in head.decode("utf-8", "replace").split("\r\n")[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            if headers.get("authorization") != f"Bearer {self._bridge_token}":
                body = json.dumps({"result": "unauthorized", "isError": True}).encode()
                await self._write_http(writer, 401, body)
                return
            length = int(headers.get("content-length") or 0)
            raw = await reader.readexactly(length) if length else b"{}"
            req = json.loads(raw.decode("utf-8"))
            assert self.tool_handler is not None
            try:
                result = await self.tool_handler(
                    str(req.get("tool") or ""), dict(req.get("args") or {})
                )
                is_err = isinstance(result, dict) and result.get("ok") is False
                payload = json.dumps({"result": result, "isError": is_err}, default=str).encode("utf-8")
            except Exception as exc:
                payload = json.dumps(
                    {"result": {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, "isError": True}
                ).encode("utf-8")
            await self._write_http(writer, 200, payload)
        except Exception:
            pass
        finally:
            writer.close()

    @staticmethod
    async def _write_http(writer: asyncio.StreamWriter, status: int, body: bytes) -> None:
        reason = "OK" if status == 200 else "Unauthorized"
        writer.write(
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n".encode("ascii")
            + body
        )
        await writer.drain()

    def _build_env_and_args(self) -> tuple[list[str], dict[str, str]]:
        node, cli = resolve_pi_paths(self.settings)
        env = dict(os.environ)
        use_bridge = (
            bool(self.tools and self.tool_handler)
            or self.spec.needs_custom_provider
            or bool(self.owned_files or self.read_roots or self.exclude_tools or self.extra_builtins)
        )
        cmd = [str(node), str(cli)] if cli is not None else [str(node)]
        args = [
            *cmd,
            "--mode", "rpc", "--no-session", "--no-themes", "--no-skills",
            "--no-prompt-templates", "--no-mcp", "--model", self.model,
        ]
        if self.extra_builtins:
            args += ["--tools", ",".join(f"+{t}" for t in self.extra_builtins)]
        if self.exclude_tools:
            args += ["--exclude-tools", ",".join(self.exclude_tools)]
        elif self.no_tools or self.read_only or use_bridge:
            args += ["--no-builtin-tools"]
        if use_bridge:
            args += ["-e", str(_BRIDGE)]
        if self.system_prompt:
            args += ["--system-prompt", self.system_prompt]
        env["HARNESS_WORKDIR"] = str(self.cwd)
        if self.max_tool_calls > 0:
            env["HARNESS_MAX_TOOL_CALLS"] = str(self.max_tool_calls)
        if self.owned_files:
            env["HARNESS_OWNED_FILES"] = json.dumps(list(self.owned_files))
        if self.read_roots:
            env["HARNESS_READ_ROOTS"] = json.dumps([str(Path(r).resolve()) for r in self.read_roots])
        if self.tools and self.tool_handler:
            env["HARNESS_BRIDGE_URL"] = self._bridge_url
            env["HARNESS_BRIDGE_TOKEN"] = self._bridge_token
            env["HARNESS_TOOLS_JSON"] = json.dumps(self.tools)
        if self.spec.needs_custom_provider:
            if self.spec.api_key:
                env["HARNESS_PROVIDER_KEY"] = self.spec.api_key
            env["HARNESS_PROVIDER_JSON"] = json.dumps({
                "name": self.spec.provider,
                "baseUrl": self.spec.base_url,
                "apiKeyEnv": "HARNESS_PROVIDER_KEY" if self.spec.api_key else "",
                "authHeader": bool(self.spec.api_key),
                "api": "openai-completions",
                "model": self.spec.model,
                "reasoning": bool(self.spec.effort and self.spec.effort != "none"),
                "contextWindow": self.settings.context_window,
                "maxTokens": self.settings.max_tokens,
            })
        elif self.spec.api_key and self.spec.provider != "command-code":
            env[f"{self.spec.provider.upper().replace('-', '_')}_API_KEY"] = self.spec.api_key
        return args, env

    async def _spawn(self) -> None:
        if self._proc and self._proc.returncode is None:
            return
        if self._proc:
            raise RuntimeError(f"pi rpc exited ({self._proc.returncode}): {self._tail()}")
        await self._start_bridge_server()
        args, env = self._build_env_and_args()
        kwargs: dict[str, Any] = {
            "cwd": str(self.cwd),
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "limit": _LIMIT,
            "env": env,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        self._proc = await asyncio.create_subprocess_exec(*args, **kwargs)
        self._tasks = [asyncio.create_task(c) for c in (self._read_stdout(), self._read_stderr())]

    async def _write(self, cmd: dict[str, Any]) -> None:
        assert self._proc and self._proc.stdin
        self._proc.stdin.write((json.dumps(cmd) + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

    async def _command(self, type_: str, **fields: Any) -> Any:
        if not self._proc or self._proc.returncode is not None:
            return None
        cmd = {"id": self._id("c"), "type": type_, **fields}
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[cmd["id"]] = future
        try:
            await self._write(cmd)
            return await future
        finally:
            self._pending.pop(cmd["id"], None)

    async def _read_stdout(self) -> None:
        assert self._proc and self._proc.stdout
        try:
            async for line in self._proc.stdout:
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    self._dispatch(msg)
        finally:
            if not self._closing:
                self._fail(RuntimeError(f"pi rpc closed stdout: {self._tail()}"))

    async def _read_stderr(self) -> None:
        assert self._proc and self._proc.stderr
        async for line in self._proc.stderr:
            self._stderr = (self._stderr + line.decode("utf-8", "replace"))[-_STDERR_TAIL:]

    def _tail(self) -> str:
        return self._stderr.strip()[-2000:] or "(no stderr)"

    def _dispatch(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        if kind == "response":
            self._resolve(msg)
        elif kind == "message_update":
            if delta := self._message_delta(msg.get("assistantMessageEvent") or {}):
                self._queue.put_nowait(delta)
        elif kind == "tool_execution_start":
            self._queue.put_nowait(Delta(
                "tool_start",
                name=msg.get("toolName") or "",
                args=msg.get("args") or msg.get("input") or {},
                agent=self.role,
            ))
        elif kind == "tool_execution_end":
            self._queue.put_nowait(Delta(
                "tool_end",
                name=msg.get("toolName") or "",
                args={"isError": bool(msg.get("isError"))},
                text=str(msg.get("result") or "")[:500],
                agent=self.role,
            ))
        elif kind == "auto_retry_start":
            self._retrying = True
        elif kind == "auto_retry_end":
            self._retrying = False
            if msg.get("success") is False:
                self._fail(RuntimeError(str(msg.get("finalError") or "model auto-retry failed")))
        elif kind == "agent_end":
            messages = msg.get("messages") or []
            if err := _last_assistant_error(messages):
                if not self._retrying:
                    self._fail(RuntimeError(err))
                return
            if self._retrying:
                return
            self._final_text = _last_assistant_text(messages)
            self._finish_turn()

    def _resolve(self, msg: dict[str, Any]) -> None:
        future = self._pending.get(msg.get("id") or "")
        if future is None or future.done():
            if not msg.get("success", True):
                self._fail(RuntimeError(str(msg.get("error") or msg)))
            return
        if msg.get("success", True):
            future.set_result(msg.get("data"))
        else:
            future.set_exception(RuntimeError(str(msg.get("error") or msg)))

    def _message_delta(self, event: dict[str, Any]) -> Delta | None:
        kind = event.get("type")
        text = event.get("delta") or event.get("text") or ""
        if kind == "text_delta":
            return Delta("text", text=text, agent=self.role)
        if kind == "thinking_delta":
            return Delta("thinking", text=text, agent=self.role)
        return None

    def _finish_turn(self) -> None:
        if self._turn and not self._turn.done():
            self._turn.set_result(None)
            self._queue.put_nowait(None)

    def _fail(self, error: RuntimeError) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._pending.clear()
        if self._turn and not self._turn.done():
            self._turn.set_exception(error)
            self._queue.put_nowait(None)


def _last_assistant_error(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages):
        if message.get("role") == "assistant":
            if message.get("stopReason") == "error" or message.get("errorMessage"):
                return str(message.get("errorMessage") or "model request failed")
            return ""
    return ""


def _last_assistant_text(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages):
        if message.get("role") == "assistant":
            content = message.get("content")
            if isinstance(content, str):
                return content
            return "".join(p.get("text", "") for p in content or [] if isinstance(p, dict))
    return ""

"""End-to-end reference tasks: real MVPs, real spikes, real execution, real audit."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

from harness.config import Settings
from harness.memory.store import MemoryStore
from harness.orchestrator.engine import StreamingOrchestrator
from harness.runtime.factory import FakeSession
from harness.runtime.protocol import ToolCall

MOCK_IMPL = '''```file:mock_db_api.py
"""Tiny mock database with a query API."""


class NotFoundError(Exception):
    """Raised when a requested row does not exist."""


_DB = {
    "users": [
        {"id": 1, "name": "Ada", "role": "admin", "active": True},
        {"id": 2, "name": "Grace", "role": "user", "active": True},
        {"id": 3, "name": "Alan", "role": "user", "active": False},
    ],
    "orders": [
        {"id": 1, "user_id": 1, "total": 42, "status": "paid"},
        {"id": 2, "user_id": 2, "total": 9, "status": "pending"},
    ],
}


def query(table, **filters):
    rows = _DB.get(table)
    if rows is None:
        raise KeyError(table)
    result = [dict(row) for row in rows]
    for key, value in filters.items():
        result = [row for row in result if row.get(key) == value]
    return result


def get(table, row_id):
    for row in _DB.get(table, []):
        if row["id"] == row_id:
            return dict(row)
    raise NotFoundError(f"{table} {row_id} not found")


def handle_request(path, **params):
    table = path.strip("/")
    try:
        if "id" in params:
            return {"status": 200, "body": get(table, int(params["id"]))}
        return {"status": 200, "body": query(table, **params)}
    except (KeyError, NotFoundError) as exc:
        return {"status": 404, "body": {"error": str(exc)}}
```

```file:test_api.py
import unittest

import mock_db_api as db


class MockDbApiTest(unittest.TestCase):
    def test_query_all_users(self):
        self.assertEqual(len(db.query("users")), 3)

    def test_filter_by_role(self):
        users = db.query("users", role="user")
        self.assertEqual([u["name"] for u in users], ["Grace", "Alan"])

    def test_filter_by_active(self):
        self.assertEqual(len(db.query("users", active=True)), 2)

    def test_get_existing_row(self):
        self.assertEqual(db.get("users", 1)["name"], "Ada")

    def test_404_for_missing_row(self):
        self.assertEqual(db.handle_request("/users", id=99)["status"], 404)
        self.assertEqual(db.handle_request("/users/99")["status"], 404)

    def test_handle_request_filters(self):
        response = db.handle_request("/orders", status="paid")
        self.assertEqual(response["status"], 200)
        self.assertEqual(len(response["body"]), 1)


if __name__ == "__main__":
    unittest.main()
```
SMOKE_CMD: python test_api.py
'''

OBSIDIAN_IMPL = '''```file:obsidian_mcp.py
"""Minimal MCP-style JSON-RPC server over a mock Obsidian vault."""

import json
import sys

VAULT = {
    "welcome.md": "# Welcome\\nThis vault stores personal notes and ideas.",
    "project.md": "# Project\\nShip the MCP server with search and read tools.",
    "ideas.md": "# Ideas\\nAdd tags, backlinks and a graph view later.",
}

TOOLS = [
    {
        "name": "search_notes",
        "description": "Search note bodies for a text query.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
    {
        "name": "read_note",
        "description": "Read one note by path.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
]


def search_notes(query):
    needle = (query or "").lower()
    return [
        {"path": path, "title": body.splitlines()[0].lstrip("# ").strip()}
        for path, body in VAULT.items()
        if needle in body.lower()
    ]


def read_note(path):
    if path not in VAULT:
        raise KeyError(f"note not found: {path}")
    return {"path": path, "text": VAULT[path]}


def _call_tool(params):
    name = params.get("name")
    arguments = params.get("arguments") or {}
    if name == "search_notes":
        return {"content": [{"type": "text", "text": json.dumps(search_notes(arguments.get("query", "")))}]}
    if name == "read_note":
        return {"content": [{"type": "text", "text": json.dumps(read_note(arguments.get("path", "")))}]}
    raise KeyError(f"unknown tool: {name}")


def handle(request):
    method = request.get("method")
    request_id = request.get("id")
    try:
        if method == "initialize":
            result = {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mock-obsidian", "version": "0.1"},
            }
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            result = _call_tool(request.get("params") or {})
        else:
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32601, "message": f"unknown method: {method}"}}
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    except Exception as exc:
        return {"jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32602, "message": str(exc)}}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        print(json.dumps(handle(json.loads(line))), flush=True)


if __name__ == "__main__":
    main()
```

```file:test_mcp.py
import json
import unittest

import obsidian_mcp


class McpServerTest(unittest.TestCase):
    def rpc(self, method, params=None, request_id=1):
        return obsidian_mcp.handle(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
        )

    def test_initialize(self):
        response = self.rpc("initialize")
        self.assertEqual(response["result"]["serverInfo"]["name"], "mock-obsidian")
        self.assertIn("tools", response["result"]["capabilities"])

    def test_tools_list(self):
        tools = self.rpc("tools/list")["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools}, {"search_notes", "read_note"})

    def test_search_notes(self):
        response = self.rpc("tools/call", {"name": "search_notes", "arguments": {"query": "project"}})
        payload = json.loads(response["result"]["content"][0]["text"])
        self.assertEqual([item["path"] for item in payload], ["project.md"])

    def test_read_note(self):
        response = self.rpc("tools/call", {"name": "read_note", "arguments": {"path": "welcome.md"}})
        payload = json.loads(response["result"]["content"][0]["text"])
        self.assertIn("Welcome", payload["text"])

    def test_unknown_tool_is_error(self):
        self.assertIn("error", self.rpc("tools/call", {"name": "nope", "arguments": {}}))


if __name__ == "__main__":
    unittest.main()
```
SMOKE_CMD: python test_mcp.py
'''

PHYSICS_IMPL = '''```file:physics.py
"""Small 2D particle physics engine with gravity and floor bounces."""

GRAVITY = 9.81


class Body:
    def __init__(self, x, y, vx=0.0, vy=0.0, radius=0.5, restitution=0.8):
        self.x = float(x)
        self.y = float(y)
        self.vx = float(vx)
        self.vy = float(vy)
        self.radius = float(radius)
        self.restitution = float(restitution)

    @property
    def kinetic_energy(self):
        return 0.5 * (self.vx * self.vx + self.vy * self.vy)

    @property
    def potential_energy(self):
        return GRAVITY * self.y


class World:
    def __init__(self, gravity=GRAVITY, floor=0.0):
        self.gravity = float(gravity)
        self.floor = float(floor)
        self.bodies = []

    def add(self, body):
        self.bodies.append(body)
        return body

    def step(self, dt):
        for body in self.bodies:
            body.vy -= self.gravity * dt
            body.x += body.vx * dt
            body.y += body.vy * dt
            if body.y - body.radius < self.floor:
                body.y = self.floor + body.radius
                if body.vy < 0:
                    body.vy = -body.vy * body.restitution
                    body.vx *= 0.98

    def total_energy(self):
        return sum(body.kinetic_energy + body.potential_energy for body in self.bodies)

    def simulate(self, steps, dt):
        history = []
        for _ in range(steps):
            self.step(dt)
            history.append(self.total_energy())
        return history
```

```file:test_physics.py
import unittest

from physics import Body, World


class PhysicsEngineTest(unittest.TestCase):
    def test_gravity_pulls_body_down(self):
        world = World()
        body = world.add(Body(0.0, 10.0))
        start = body.y
        for _ in range(10):
            world.step(0.02)
        self.assertLess(body.y, start)

    def test_floor_bounce_reverses_velocity(self):
        world = World()
        body = world.add(Body(0.0, 1.0, vy=-10.0))
        saw_bounce = False
        for _ in range(200):
            world.step(0.02)
            self.assertGreaterEqual(body.y - body.radius, world.floor - 1e-9)
            if body.vy > 0:
                saw_bounce = True
        self.assertTrue(saw_bounce)

    def test_energy_is_bounded(self):
        world = World()
        world.add(Body(0.0, 10.0))
        initial = world.total_energy()
        history = world.simulate(500, 0.02)
        self.assertLessEqual(max(history), initial + 1e-6)
        self.assertGreaterEqual(min(history), 0.0)


if __name__ == "__main__":
    unittest.main()
```
SMOKE_CMD: python test_physics.py
'''

SPIKE_CODE = r'''
import json
import os

inputs = json.loads(os.environ.get("HARNESS_INPUTS", "{}"))
config = json.loads(os.environ.get("HARNESS_CONFIG", "{}"))
dt = float(inputs.get("dt", 0.02))
steps = int(inputs.get("steps", 200))
k = float(inputs.get("k", 1.0))
integrator = config.get("integrator", "euler")
x, v = 1.0, 0.0
initial = 0.5 * v * v + 0.5 * k * x * x
energies = []
for _ in range(steps):
    if integrator == "symplectic":
        v -= k * x * dt
        x += v * dt
    else:
        a = -k * x
        x_next = x + v * dt
        v_next = v + a * dt
        x, v = x_next, v_next
    energies.append(0.5 * v * v + 0.5 * k * x * x)
final = energies[-1]
drift = (final - initial) / initial
print(json.dumps({
    "integrator": integrator,
    "initial_energy": initial,
    "final_energy": final,
    "energy_drift": drift,
    "steps": steps,
}))
'''


async def _drain(iterator):
    return [event async for event in iterator]


def _factory(responder):
    def make(settings, *, role="", tools=None, tool_handler=None, **kwargs):
        return FakeSession(responder, role=role, tools=tools, tool_handler=tool_handler)

    return make


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        runs_dir=tmp_path / "runs",
        memory_db=tmp_path / "memory.db",
        enable_web_search=False,
    )


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _audits(events: list[dict]) -> list[dict]:
    return [event for event in events if event["kind"] == "stage/audit"]


def _tool_block(*calls: dict) -> list[ToolCall]:
    return [ToolCall(c["tool"], c.get("args") or {}) for c in calls]


def _write_calls(bundle: str, only: str | None = None) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for name, body in re.findall(r"```file:([^\n`]+)\n(.*?)```", bundle, re.DOTALL):
        if only is None or name.strip() == only:
            calls.append(ToolCall("write", {"path": name.strip(), "content": body}))
    return calls


def _task_responder(smoke_name: str, kind: str):
    """Planning, PRD, spec, implementation, QA and auditor replies for one reference task."""
    test_file = {"mock-db": "test_api.py", "obsidian-mcp": "test_mcp.py"}[kind]
    impl_body = {"mock-db": MOCK_IMPL, "obsidian-mcp": OBSIDIAN_IMPL}[kind]
    state = {"orch": 0, "prd": 0}
    plan = (
        "## Plan\n"
        f"1. Build the {kind} MVP.\n"
        "2. Cover it with a real test.\n"
        f"PIVOTAL: {kind} can be built with the standard library -> inference(prompt): no external deps\n"
    )
    prd = (
        "# PRD\n"
        f"## Goal\nDeliver the {kind} MVP.\n"
        "## Requirements\n"
        "- Expose the public request surface.\n"
        "- Cover filtering and error handling.\n"
        f"## Scope\n- Standalone module with a {test_file} smoke test.\n"
    )
    spec = (
        "# Technical Spec\n"
        "## API Interface\n"
        "- Public functions and classes for the domain model.\n"
        f"## Test\n- python {test_file}\n"
    )
    impl_md = f"## Implementation\nSMOKE_CMD: python {test_file}\n"
    qa_md = "## Verification\nQA verified exit 0 from the smoke test.\n"

    def responder(prompt: str, steers: list[str], role: str):
        if role == "research":
            return plan
        if role == "prd_spec":
            state["prd"] += 1
            return prd if state["prd"] == 1 else spec
        if role == "implementation":
            if "## Tool Results" in prompt:
                return f"Wrote {smoke_name} and {test_file}."
            return _write_calls(impl_body)
        if role == "qa":
            return f"QA verified the smoke run for file:{smoke_name} exits 0."
        if role == "auditor":
            return "PASS"
        if role != "orchestrator":
            return "ok"
        if "## Current Run State" in prompt:
            return f"The {kind} MVP is in file:{smoke_name}; see plan.md for the staged plan."
        state["orch"] += 1
        step = state["orch"]
        if step == 1:
            return _tool_block(
                {"tool": "tasks", "args": {"action": "create", "title": f"Build the {kind} MVP", "stage": "planning", "owner": "planner", "artifact": "plan.md"}},
                {"tool": "spawn_expert", "args": {"role": "research", "name": "planner", "brief": "Research and plan the MVP."}},
            )
        if step == 2:
            return _tool_block({"tool": "write", "args": {"target": "artifact/planning", "content": plan}})
        if step == 3:
            return _tool_block(
                {"tool": "audit_stage", "args": {"stage": "planning"}},
                {"tool": "spawn_expert", "args": {"role": "prd_spec", "name": "prd", "brief": "Draft the PRD."}},
            )
        if step == 4:
            return _tool_block({"tool": "write", "args": {"target": "artifact/prd", "content": prd}})
        if step == 5:
            return _tool_block(
                {"tool": "audit_stage", "args": {"stage": "prd"}},
                {"tool": "expert", "args": {"action": "message", "name": "prd", "message": "Write technical spec"}},
            )
        if step == 6:
            return _tool_block({"tool": "write", "args": {"target": "artifact/spec", "content": spec}})
        if step == 7:
            return _tool_block({"tool": "audit_stage", "args": {"stage": "spec"}})
        if step == 8:
            return _tool_block(
                {"tool": "spawn_expert", "args": {"role": "implementation", "name": "impl", "brief": f"Implement the {kind} MVP files."}},
            )
        if step == 9:
            return _tool_block({"tool": "write", "args": {"target": "artifact/implementation", "content": impl_md}})
        if step == 10:
            return _tool_block(
                {"tool": "audit_stage", "args": {"stage": "implementation"}},
                {"tool": "spawn_expert", "args": {"role": "qa", "name": "qa", "brief": "Verify the smoke run."}},
            )
        if step == 11:
            return _tool_block({"tool": "write", "args": {"target": "artifact/qa", "content": qa_md}})
        if step == 12:
            return _tool_block({"tool": "audit_stage", "args": {"stage": "qa"}})
        return (
            f"Built the {kind} MVP in file:{smoke_name}; the plan is plan.md "
            f"and the smoke test is file:{test_file}."
        )

    return responder


def test_reference_mock_db_api(tmp_path) -> None:
    orch = StreamingOrchestrator(
        _settings(tmp_path),
        session_factory=_factory(_task_responder("mock_db_api.py", "mock-db")),
    )
    try:
        events = asyncio.run(
            _drain(orch.send("Build a mock database query API with filtering and 404 handling"))
        )
        assert all(verdict["data"]["ok"] is True for verdict in _audits(events))
        assert {"planning", "prd", "spec", "implementation", "qa"} <= set(orch.get_artifacts())
        assert {"mock_db_api.py", "test_api.py"} <= set(orch.list_workdir_files())

        workdir = orch.ctx.workdir
        smoke = subprocess.run(
            [sys.executable, "test_api.py"],
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert smoke.returncode == 0, smoke.stdout + smoke.stderr

        db = _load_module(workdir / "mock_db_api.py", "mock_db_api_e2e")
        assert [row["name"] for row in db.query("users", role="user")] == ["Grace", "Alan"]
        assert db.query("users", active=True) and len(db.query("users", active=True)) == 2
        assert db.get("users", 1)["name"] == "Ada"
        assert db.handle_request("/orders", status="paid")["body"][0]["total"] == 42
        assert db.handle_request("/users", id=99)["status"] == 404
        assert db.handle_request("/missing")["status"] == 404

        question = asyncio.run(_drain(orch.send("How is the API implemented?")))
        answer = "".join(e["data"]["text"] for e in question if e["kind"] == "chunk")
        assert "file:mock_db_api.py" in answer
        validation = [e for e in question if e["kind"] == "response/validation"]
        assert validation and all(not e["data"]["violations"] for e in validation)
    finally:
        orch.close()


def test_reference_obsidian_mcp_server(tmp_path) -> None:
    orch = StreamingOrchestrator(
        _settings(tmp_path),
        session_factory=_factory(_task_responder("obsidian_mcp.py", "obsidian-mcp")),
    )
    try:
        events = asyncio.run(
            _drain(
                orch.send(
                    "Build an Obsidian MCP server exposing search_notes and read_note over JSON-RPC"
                )
            )
        )
        assert all(verdict["data"]["ok"] is True for verdict in _audits(events))
        assert {"planning", "prd", "spec", "implementation", "qa"} <= set(orch.get_artifacts())
        assert {"obsidian_mcp.py", "test_mcp.py"} <= set(orch.list_workdir_files())

        workdir = orch.ctx.workdir
        smoke = subprocess.run(
            [sys.executable, "test_mcp.py"],
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert smoke.returncode == 0, smoke.stdout + smoke.stderr

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "search_notes", "arguments": {"query": "project"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "read_note", "arguments": {"path": "welcome.md"}},
            },
        ]
        proc = subprocess.run(
            [sys.executable, "obsidian_mcp.py"],
            cwd=workdir,
            input="\n".join(json.dumps(item) for item in requests) + "\n",
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        assert [reply["id"] for reply in replies] == [1, 2, 3, 4]
        assert replies[0]["result"]["serverInfo"]["name"] == "mock-obsidian"
        assert {tool["name"] for tool in replies[1]["result"]["tools"]} == {
            "search_notes",
            "read_note",
        }
        found = json.loads(replies[2]["result"]["content"][0]["text"])
        assert [note["path"] for note in found] == ["project.md"]
        note = json.loads(replies[3]["result"]["content"][0]["text"])
        assert "Welcome" in note["text"]
    finally:
        orch.close()


def test_reference_physics_engine_with_spike(tmp_path) -> None:
    spike = {
        "id": "oscillator-drift",
        "hypothesis": "Symplectic Euler keeps oscillator energy bounded while explicit Euler drifts",
        "code": SPIKE_CODE,
        "inputs": {"dt": 0.02, "steps": 200, "k": 1.0},
        "configs": [{"integrator": "euler"}, {"integrator": "symplectic"}],
    }
    state = {"orch": 0, "prd": 0}
    plan = (
        "## Plan\n"
        "1. Prove the integrator choice with a real energy-drift spike.\n"
        "2. Build a 2D particle engine with gravity and floor collision.\n"
        "PIVOTAL: energy drift needs empirical comparison -> inference(prompt): spike requested\n"
    )
    prd = (
        "# PRD\n"
        "## Goal\nDeliver a 2D particle engine.\n"
        "## Requirements\n"
        "- Gravity pulls bodies down.\n"
        "- Floor collisions bounce with restitution.\n"
        "- Energy stays bounded during simulation.\n"
    )
    spec = (
        "# Technical Spec\n"
        "## API Interface\n"
        "- Body with kinetic and potential energy properties.\n"
        "- World with step, simulate, total_energy.\n"
        "PIVOTAL: symplectic Euler bounds oscillator energy drift -> exp:oscillator-drift\n"
        "## Test\n- python test_physics.py\n"
    )
    impl_md = "## Implementation\nSMOKE_CMD: python test_physics.py\n"
    qa_md = "## Verification\nQA verified exit 0 from the smoke test.\n"

    def responder(prompt: str, steers: list[str], role: str):
        if role == "research":
            return plan
        if role == "prd_spec":
            if "## Tool Results" in prompt:
                return spec
            state["prd"] += 1
            if state["prd"] == 1:
                return prd
            return _tool_block({"tool": "run_spike", "args": spike})
        if role == "implementation":
            if "## Tool Results" in prompt:
                return "Implemented physics module."
            if "Write test_physics.py only." in prompt:
                return _write_calls(PHYSICS_IMPL, "test_physics.py")
            if "Write physics.py only." in prompt:
                return _write_calls(PHYSICS_IMPL, "physics.py")
            return _write_calls(PHYSICS_IMPL)
        if role == "qa":
            return "QA verified gravity, floor bounce and bounded energy in file:test_physics.py."
        if role == "auditor":
            return "PASS"
        if role != "orchestrator":
            return "ok"
        if "## Current Run State" in prompt:
            return (
                "The engine is in file:physics.py, tested by file:test_physics.py, "
                "and the spike is exp:oscillator-drift."
            )
        state["orch"] += 1
        step = state["orch"]
        if step == 1:
            return _tool_block(
                {"tool": "tasks", "args": {"action": "create", "title": "Build the 2D physics engine", "stage": "planning", "owner": "planner", "artifact": "plan.md"}},
                {"tool": "spawn_expert", "args": {"role": "research", "name": "planner", "brief": "Research and plan the engine."}},
            )
        if step == 2:
            return _tool_block({"tool": "write", "args": {"target": "artifact/planning", "content": plan}})
        if step == 3:
            return _tool_block(
                {"tool": "audit_stage", "args": {"stage": "planning"}},
                {"tool": "spawn_expert", "args": {"role": "prd_spec", "name": "prd", "brief": "Draft the PRD."}},
            )
        if step == 4:
            return _tool_block({"tool": "write", "args": {"target": "artifact/prd", "content": prd}})
        if step == 5:
            return _tool_block(
                {"tool": "audit_stage", "args": {"stage": "prd"}},
                {"tool": "expert", "args": {"action": "message", "name": "prd", "message": "Write technical spec"}},
            )
        if step == 6:
            return _tool_block({"tool": "write", "args": {"target": "artifact/spec", "content": spec}})
        if step == 7:
            return _tool_block({"tool": "audit_stage", "args": {"stage": "spec"}})
        if step == 8:
            return _tool_block(
                {"tool": "spawn_expert", "args": {"role": "implementation", "name": "impl-engine", "brief": "Write physics.py only.", "owned_files": ["physics.py"]}},
                {"tool": "spawn_expert", "args": {"role": "implementation", "name": "impl-tests", "brief": "Write test_physics.py only.", "owned_files": ["test_physics.py"]}},
            )
        if step == 9:
            return _tool_block({"tool": "write", "args": {"target": "artifact/implementation", "content": impl_md}})
        if step == 10:
            return _tool_block(
                {"tool": "audit_stage", "args": {"stage": "implementation"}},
                {"tool": "spawn_expert", "args": {"role": "qa", "name": "qa", "brief": "Verify the smoke run."}},
            )
        if step == 11:
            return _tool_block({"tool": "write", "args": {"target": "artifact/qa", "content": qa_md}})
        if step == 12:
            return _tool_block({"tool": "audit_stage", "args": {"stage": "qa"}})
        return (
            "Built the 2D physics engine in file:physics.py, covered by file:test_physics.py; "
            "the plan is plan.md and the integrator proof is exp:oscillator-drift."
        )

    memory = MemoryStore(tmp_path / "memory.db")
    orch = StreamingOrchestrator(
        _settings(tmp_path), session_factory=_factory(responder), memory=memory
    )
    try:
        events = asyncio.run(
            _drain(
                orch.send(
                    "Build a 2D physics engine with gravity and floor bounce, proving the integrator with a spike"
                )
            )
        )
        assert all(verdict["data"]["ok"] is True for verdict in _audits(events))
        assert {"planning", "prd", "spec", "implementation", "qa"} <= set(orch.get_artifacts())

        spike_events = [event for event in events if event["kind"] == "spike"]
        assert len(spike_events) == 1
        outcomes = spike_events[0]["data"]["outcomes"]
        assert len(outcomes) == 2
        assert {outcome["config"]["integrator"] for outcome in outcomes} == {
            "euler",
            "symplectic",
        }
        assert all(outcome["exit_code"] == 0 for outcome in outcomes)
        assert all(outcome["repro_key"] and len(outcome["repro_key"]) == 16 for outcome in outcomes)
        assert len({outcome["repro_key"] for outcome in outcomes}) == 2

        drifts = {}
        for outcome in outcomes:
            payload = json.loads(outcome["stdout"].strip().splitlines()[-1])
            drifts[outcome["config"]["integrator"]] = payload["energy_drift"]
        assert abs(drifts["symplectic"]) < abs(drifts["euler"])

        stored = memory.recent(kind="experiment")
        assert len(stored) >= 2
        assert all(row["repro_key"] for row in stored)
        assert len({row["repro_key"] for row in stored}) >= 2

        assert "exp:oscillator-drift" in orch.get_artifacts()["spec"]
        assert {"physics.py", "test_physics.py"} <= set(orch.list_workdir_files())

        workdir = orch.ctx.workdir
        smoke = subprocess.run(
            [sys.executable, "test_physics.py"],
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert smoke.returncode == 0, smoke.stdout + smoke.stderr

        physics = _load_module(workdir / "physics.py", "physics_e2e")
        world = physics.World()
        body = world.add(physics.Body(0.0, 10.0))
        start_y = body.y
        initial = world.total_energy()
        history = []
        bounced = False
        for _ in range(400):
            world.step(0.02)
            history.append(world.total_energy())
            if body.y <= body.radius + 1e-9 and body.vy > 0:
                bounced = True
        assert body.y < start_y
        assert bounced
        assert max(history) <= initial + 1e-6
        assert min(history) >= 0.0
    finally:
        orch.close()
        memory.close()

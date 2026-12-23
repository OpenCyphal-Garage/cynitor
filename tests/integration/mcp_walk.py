#!/usr/bin/env python3
"""Integration test: the MCP adapter (mcp_server/) on a real server, on the simulated bus.

The adapter's own tests mock Cynitor's API; this checks that the two fit. It
starts the server with a token, as api_walk.py does, and the adapter over
stdio, as an AI agent's MCP client does, and calls each of its tools: every
one has to answer without an error, with what the demo sensor gives it to
tell.

Run from the repository root (needs server/requirements.txt and
mcp_server/requirements.txt):
    python3 tests/integration/mcp_walk.py
"""

import asyncio
import sys
import tempfile
from pathlib import Path

from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client

from api_walk import Server, check, named_node

ADAPTER = Path(__file__).resolve().parents[2] / "mcp_server" / "server.py"
TOKEN = "integration-test-token"
TEMPERATURE, UNTYPED = 1620, 1700  # subjects of the demo sensor: its registers name a type for the first only


async def ask(server: Server, calls: dict) -> tuple[set[str], dict]:
    """The tools the adapter offers, and what those in ``calls`` answer."""
    adapter = StdioServerParameters(command=sys.executable, args=[str(ADAPTER)],
                                    env={"CYNITOR_URL": server.base, "CYNITOR_AUTH_TOKEN": TOKEN})
    async with Client(stdio_client(adapter)) as client:
        offered = {tool.name for tool in (await client.list_tools()).tools}
        return offered, {tool: await client.call_tool(tool, arguments)
                         for tool, (arguments, _) in calls.items() if tool in offered}


def walk(server: Server) -> None:
    found = server.wait_until(lambda: named_node(server))
    check(found is not None, "the server starts and names the simulated bus's demo sensor")
    node_id = found[0]
    decoded = server.wait_until(lambda: server.request("GET", f"/api/latest/subject/{TEMPERATURE}")[0] == 200)
    check(bool(decoded), "its temperature decodes")
    check(server.request("POST", "/api/recordings", {"name": "mcp walk"})[0] == 201, "a recording starts")

    calls = {  # tool: (its arguments, what its answer holds)
        "get_status": ({}, 'can_interface: "sim:classic"'),
        "list_nodes": ({}, f'{node_id}: "demo.sensor", NOMINAL, OPERATIONAL'),
        "get_node_detail": ({"node_id": node_id}, "kelvin = "),
        "get_node_registers": ({"node_id": node_id}, f'"uavcan.pub.temperature.id" = "{TEMPERATURE}"'),
        "get_latest_subject": ({"subject_id": TEMPERATURE}, "kelvin = "),
        "guess_subject_type": ({"subject_id": UNTYPED}, '"uavcan.si.unit.velocity.Vector3.1.0": '),
        "get_node_services": ({"node_id": node_id}, '430 "uavcan.node.GetInfo.1.0", request: no fields'),
        "get_bus_events": ({"types": ["first_seen"]}, f"node {node_id} first_seen"),
        "get_node_history": ({"node_id": node_id}, f"node {node_id} first_seen"),
        "list_recordings": ({}, '"mcp walk"'),
        "lookup_dsdl_type": ({"full_name": "uavcan.node.Heartbeat.1.0"}, "uint32 uptime"),
    }
    offered, answers = asyncio.run(ask(server, calls))
    check(offered == set(calls), f"the adapter offers the {len(calls)} tools called here: {sorted(offered)}")
    for tool, (_, expected) in calls.items():
        text = answers[tool].content[0].text
        check(not answers[tool].is_error and expected in text, f"{tool} answers {text[:160]!a}")


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        server = Server(Path(tmp), ["--can", "sim:classic"], token=TOKEN)
        try:
            walk(server)
        finally:
            server.stop()
    print("All checks passed")


if __name__ == "__main__":
    main()

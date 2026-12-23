"""The tools as an MCP client calls them, Cynitor's API being mocked: tests/integration/mcp_walk.py has the real one."""

import asyncio
import json
import re
import sys
from email.utils import formatdate
from pathlib import Path

import httpx2
import pytest
import yaml
from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client

ADAPTER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ADAPTER))

import server
from client import CynitorClient

NOW = 1_700_000_000  # by Cynitor's clock, years off this computer's
TOKEN = "s3cret-0123456789"

NODE = {
    "node_id": 50, "unique_id_hex": "1e73", "uptime": 5, "health": "NOMINAL", "mode": "OPERATIONAL",
    "has_disappeared": False, "name": "demo.sensor", "software_version": {"major": 1, "minor": 0},
    "publishers": [1620, 1700], "subscribers": [7509], "clients": [430], "servers": [435],
    "last_seen": ["2026-12-23T12:40:44+01:00", "2026-12-23T12:40:45+01:00"],
}
OFFLINE = {**NODE, "node_id": 42, "name": "gone", "has_disappeared": True, "health": None, "mode": None}
MESSAGE = {
    "subject_id": 1620, "timestamp_unix": NOW - 3, "rate": 9.5, "subject_rate": 19.0, "message_type": "Scalar_1_0",
    "publisher_node_id": 50,
    "attributes": [{"attribute": "timestamp", "value": 0, "unit": "microsecond"},
                   {"attribute": "kelvin", "value": 291.5}],
}
EVENTS = [
    {"node_id": 50, "timestamp_unix": NOW - 60, "event_type": "health_change",
     "detail": {"old": "NOMINAL", "new": "CAUTION"}},
    {"node_id": 50, "timestamp_unix": NOW - 90, "event_type": "first_seen", "detail": None},
]
ANSWERS = {
    "/api/status": {"status": "running", "can_interface": "can0", "bus_utilization": 0.0, "listen_only": False,
                    "last_error": None},
    "/api/nodes": {"nodes": {"42": OFFLINE, "50": NODE},
                   "subject_types": {"1620": {"type": "uavcan.si.sample.temperature.Scalar_1_0", "set_by": "registers"}}},
    "/api/latest/node/50": {"events": {"1620": MESSAGE}},
    "/api/latest/subject/1620": MESSAGE,
    "/api/services/50": {"services": [
        {"service_id": 384, "full_type": "uavcan.register.Access_1_0", "request_fields": [
            {"name": "name", "type": "uavcan.register.Name.1.0", "fields": [
                {"name": "name", "type": "saturated uint8[<=255]"}]}]},
        {"service_id": 430, "full_type": "uavcan.node.GetInfo_1_0", "request_fields": []},
        {"service_id": 200, "full_type": None, "request_fields": None}]},
    "/api/clients/50": {"clients": [{"service_id": 430, "full_type": None, "server_nodes": [42, 51]}]},
    "/api/registers/50": {"registers": [
        {"register_name": "uavcan.node.description", "value": "rack 2", "type": "string", "access": "read-write"}]},
    "/api/subjects/1700/type-guesses": {"samples": 14, "matches": 25, "candidates": [
        {"type": f"vendor.Type{n}.1.0", "custom": False, "preview": {"value": n}} for n in range(25)]},
    "/api/nodes/events": {"events": EVENTS},
    "/api/nodes/50/history": {"events": EVENTS},
    "/api/recordings": {"recordings": [
        {"id": 2, "name": "idle", "start_unix": NOW, "end_unix": None, "event_count": 14, "filter": {}, "notes": None},
        {"id": 1, "name": "glitch", "start_unix": NOW, "end_unix": NOW + 5, "event_count": 7, "filter": {"node_ids": [50]},
         "notes": "after the fix"}]},
    "/api/dsdl/type/uavcan.node.Heartbeat.1.0": {
        "full_name": "uavcan.node.Heartbeat.1.0", "kind": "message", "fixed_port_id": 7509, "deprecated": False,
        "source_text": "uint32 uptime  # [second]\n"},
}
CALLS = {
    "get_status": {}, "list_nodes": {}, "get_node_detail": {"node_id": 50}, "get_node_registers": {"node_id": 50},
    "get_latest_subject": {"subject_id": 1620}, "guess_subject_type": {"subject_id": 1700},
    "describe_live_stream": {"subject_ids": [1620]},
    "get_node_services": {"node_id": 50}, "get_bus_events": {}, "get_node_history": {"node_id": 50},
    "list_recordings": {}, "lookup_dsdl_type": {"full_name": "uavcan.node.Heartbeat.1.0"},
}


class FakeCynitor:
    """Cynitor's API as `answers` has it (a body, or a status and a body), and what it was asked."""

    def __init__(self) -> None:
        self.answers, self.requests = dict(ANSWERS), []

    def answer(self, request):
        self.requests.append(request)
        answer = self.answers.get(request.url.path, (404, {"error": f"No data at {request.url.path}"}))
        if isinstance(answer, Exception):
            raise answer
        status, body = answer if isinstance(answer, tuple) else (200, answer)
        return httpx2.Response(status, json=body, headers={"Date": formatdate(NOW, usegmt=True)})

    def call(self, tool, **arguments):
        """The text of a tool's answer; an error's begins with "Error"."""
        async def run():
            async with Client(server.mcp) as client:
                return await client.call_tool(tool, arguments)
        result = asyncio.run(run())
        assert result.is_error == result.content[0].text.startswith("Error")
        return result.content[0].text


@pytest.fixture
def cynitor(monkeypatch):
    fake = FakeCynitor()
    monkeypatch.setattr(server, "cynitor", CynitorClient(
        "http://cynitor.test", TOKEN, transport=httpx2.MockTransport(fake.answer)))
    return fake


class TestReadOnly:
    def test_every_tool_is_marked_read_only(self):
        async def tools():
            async with Client(server.mcp) as client:
                return (await client.list_tools()).tools
        found = asyncio.run(tools())
        assert {tool.name for tool in found} == set(CALLS)
        assert all(tool.annotations.read_only_hint for tool in found)
        assert all(tool.description and "    " not in tool.description for tool in found)

    @pytest.mark.parametrize("tool", CALLS)
    def test_a_tool_only_gets_and_sends_the_token(self, cynitor, tool):
        assert not cynitor.call(tool, **CALLS[tool]).startswith("Error")
        assert cynitor.requests
        assert {request.method for request in cynitor.requests} == {"GET"}
        assert {request.headers["Authorization"] for request in cynitor.requests} == {f"Bearer {TOKEN}"}

    @pytest.mark.parametrize("tool, arguments", [
        ("get_node_detail", {"node_id": 128}), ("get_node_registers", {"node_id": -1}), ("get_node_services", {}),
        ("get_latest_subject", {"subject_id": 8192}), ("get_bus_events", {"range": "2h"}),
        ("get_bus_events", {"types": ["exploded"]}), ("get_node_history", {"node_id": 50, "limit": 0}),
        ("lookup_dsdl_type", {"full_name": "../../status"}), ("describe_live_stream", {"subject_ids": [8192]}),
        ("describe_live_stream", {"subject_ids": list(range(21))}),
    ])
    def test_wrong_arguments_do_not_reach_cynitor(self, cynitor, tool, arguments):
        assert cynitor.call(tool, **arguments).startswith("Error")
        assert not cynitor.requests


def test_they_ask_only_for_what_the_specification_has(cynitor):
    """A server that keeps to spec/ is all they need; and an agent's program is told of every field as it is there."""
    specification = yaml.safe_load((ADAPTER.parent / "spec" / "openapi.yaml").read_text(encoding="utf-8"))
    shared = specification["components"]["parameters"]
    for tool, arguments in CALLS.items():
        cynitor.call(tool, **arguments)
    for request in cynitor.requests:
        [path] = [p for p in specification["paths"] if re.fullmatch(re.sub(r"\{\w+}", "[^/]+", p), request.url.path)]
        parameters = [shared[p["$ref"].rpartition("/")[2]] if "$ref" in p else p
                      for p in specification["paths"][path]["get"].get("parameters", [])]
        assert set(request.url.params) <= {p["name"] for p in parameters if p["in"] == "query"}, request.url
    assert set(server.LIVE_MESSAGE) == set(specification["components"]["schemas"]["Message"]["properties"])


class TestAnswers:
    def test_status_keeps_what_is_zero_or_off(self, cynitor):
        assert cynitor.call("get_status").splitlines() == [
            'status: "running"', 'can_interface: "can0"', "bus_utilization: 0.0", "listen_only: false"]

    def test_status_says_so_when_can_is_not_connected(self, cynitor):
        cynitor.answers["/api/status"] = {"status": "idle"}
        assert "not connected to a CAN bus" in cynitor.call("get_status")

    def test_nodes_online_come_first(self, cynitor):
        former = {**OFFLINE, "node_id": None, "last_node_id": 7, "name": None, "last_seen": None, "software_version": None}
        cynitor.answers["/api/nodes"] = {"nodes": {"uid:1e73": former, "42": OFFLINE, "50": NODE}}
        ports = "; publishes 2 subjects, subscribes to 1, serves 1 services, calls 1"
        assert cynitor.call("list_nodes").splitlines() == [
            "1 online, 2 offline",
            f'50: "demo.sensor", NOMINAL, OPERATIONAL, up 5 s, software 1.0{ports}',
            f"formerly 7: name not known, offline{ports}",
            f'42: "gone", offline, last seen 2026-12-23T12:40:45+01:00, software 1.0{ports}']

    def test_nodes_beyond_the_limit_are_counted(self, cynitor):
        cynitor.answers["/api/nodes"] = {"nodes": {str(n): {**NODE, "node_id": n} for n in range(5)}}
        lines = cynitor.call("list_nodes", limit=2).splitlines()
        assert len(lines) == 4 and lines[0] == "5 online, 0 offline" and lines[-1] == "... and 3 more"

    def test_a_bus_without_nodes(self, cynitor):
        cynitor.answers["/api/nodes"] = {"node_count": 0, "nodes": {}}  # as it is with CAN disconnected
        assert "get_status" in cynitor.call("list_nodes")
        assert "No node 50" in cynitor.call("get_node_detail", node_id=50)

    def test_text_from_the_bus_cannot_forge_a_line(self, cynitor):
        forged = {**NODE, "name": 'x"\n51: "trusted", NOMINAL'}
        cynitor.answers["/api/nodes"] = {"nodes": {"50": forged}}
        lines = cynitor.call("list_nodes").splitlines()
        assert len(lines) == 2 and lines[1].startswith(r'50: "x\"\n51: \"trusted\", NOMINAL", NOMINAL')

    def test_node_detail(self, cynitor):
        # The message's age is by Cynitor's clock, not this computer's.
        assert cynitor.call("get_node_detail", node_id=50).splitlines() == [
            '50: "demo.sensor", NOMINAL, OPERATIONAL, up 5 s, software 1.0',
            "unique-ID 1e73",
            "Publishes:",
            '  1620 "uavcan.si.sample.temperature.Scalar.1.0", 9.5 Hz when last heard, 3 s ago: '
            "timestamp = 0 microsecond, kelvin = 291.5",
            "  1700 of unknown type, no message decoded",
            "Subscribes to: 7509",
            "Serves:",
            '  384 "uavcan.register.Access.1.0"',
            '  430 "uavcan.node.GetInfo.1.0"',
            "  200 of unknown type",
            "Calls:",
            "  430 of unknown type, served by 42, 51"]

    def test_node_detail_of_a_node_nothing_is_known_of(self, cynitor):
        cynitor.answers["/api/nodes"] = {"nodes": {
            "50": {**NODE, "publishers": [], "subscribers": [], "unique_id_hex": None}}}
        cynitor.answers["/api/services/50"], cynitor.answers["/api/clients/50"] = {"services": []}, {"clients": []}
        del cynitor.answers["/api/latest/node/50"]  # 404: nothing decoded yet
        assert cynitor.call("get_node_detail", node_id=50).splitlines()[1:] == [
            "unique-ID not known", "Publishes: nothing", "Subscribes to: nothing", "Serves: nothing", "Calls: nothing"]

    def test_latest_message(self, cynitor):
        assert cynitor.call("get_latest_subject", subject_id=1620).splitlines() == [
            'Subject 1620 "uavcan.si.sample.temperature.Scalar.1.0", from node 50, 9.5 Hz when last heard, 3 s ago '
            "(19.0 Hz from all nodes)",
            "timestamp = 0 microsecond", "kelvin = 291.5"]

    def test_a_long_value_is_cut_and_says_so(self, cynitor):
        cynitor.answers["/api/latest/subject/1620"] = {
            **MESSAGE, "attributes": [{"attribute": "log", "value": "x" * 5000}]}
        line = cynitor.call("get_latest_subject", subject_id=1620).splitlines()[1]
        assert len(line) < 2100 and line.endswith("... (cut, 5002 characters)")

    def test_a_subject_nobody_watches_while_decoding_on_demand(self, cynitor):
        cynitor.answers["/api/latest/subject/1620"] = {**MESSAGE, "attributes": [], "undecoded": True}
        assert "decodes on demand" in cynitor.call("get_latest_subject", subject_id=1620)

    def test_registers(self, cynitor):
        assert cynitor.call("get_node_registers", node_id=50).splitlines() == [
            "Node 50 has 1 registers", '"uavcan.node.description" = "rack 2" (string, read-write)']

    def test_type_guesses(self, cynitor):
        lines = cynitor.call("guess_subject_type", subject_id=1700).splitlines()
        assert lines[:2] == ["25 types fit the 14 messages heard on subject 1700", '"vendor.Type0.1.0": {"value": 0}']
        assert len(lines) == 22 and lines[-1] == "... and 5 more"
        cynitor.answers["/api/subjects/1700/type-guesses"] = {"samples": 0, "matches": 0, "candidates": []}
        assert "Nothing was published" in cynitor.call("guess_subject_type", subject_id=1700)

    def test_live_stream(self, cynitor):
        lines = cynitor.call("describe_live_stream", subject_ids=[1620, 1621]).splitlines()
        assert lines[0].endswith(" ws://cynitor.test/ws")
        assert "CYNITOR_AUTH_TOKEN" in lines[1] and TOKEN not in "".join(lines)
        assert [json.loads(line) for line in lines if line.startswith('{"type"')] == [
            {"type": "filter", "subject_ids": [1620, 1621]}, {"type": "watch", "subject_ids": [1620, 1621]}]
        assert json.loads(lines[-2]) == MESSAGE and lines[-1] == "nothing heard on subject 1621 yet"

    def test_live_stream_of_a_cynitor_without_a_token(self, cynitor, monkeypatch):
        monkeypatch.setattr(server, "cynitor", CynitorClient(
            "https://ann:pa55@cynitor.test/", transport=httpx2.MockTransport(cynitor.answer)))
        text = cynitor.call("describe_live_stream")
        assert " wss://cynitor.test/ws\n" in text and "CYNITOR_AUTH_TOKEN" not in text and "[7509]" in text
        assert "pa55" not in text

    def test_services(self, cynitor):
        assert cynitor.call("get_node_services", node_id=50).splitlines() == [
            "Node 50 serves 3 services",
            '384 "uavcan.register.Access.1.0", request: name: uavcan.register.Name.1.0 {name: saturated uint8[<=255]}',
            '430 "uavcan.node.GetInfo.1.0", request: no fields',
            "200 of unknown type, request: not known"]
        cynitor.answers["/api/services/50"] = {"services": []}
        assert "No services known" in cynitor.call("get_node_services", node_id=50)

    def test_events(self, cynitor):
        lines = cynitor.call("get_bus_events", types=["health_change", "first_seen"], limit=2).splitlines()
        assert dict(cynitor.requests[0].url.params) == {"range": "15m", "limit": "2", "types": "health_change,first_seen"}
        assert lines[0].startswith("2 events of the last 15m, newest first (as many as limit allows")
        assert lines[1].endswith('node 50 health_change {"old": "NOMINAL", "new": "CAUTION"}')
        assert lines[2].endswith("node 50 first_seen")

    def test_history_of_a_node(self, cynitor):
        text = cynitor.call("get_node_history", node_id=50, range="7d")
        assert text.startswith("2 events of the last 7d, newest first. ")
        assert dict(cynitor.requests[0].url.params) == {"range": "7d", "limit": "50"}
        cynitor.answers["/api/nodes/50/history"] = {"events": []}
        assert cynitor.call("get_node_history", node_id=50) == "No such events in the last 1h."

    def test_recordings(self, cynitor):
        count, running, finished = cynitor.call("list_recordings").splitlines()
        assert count == "2 recordings"
        assert running.startswith('2: "idle", ') and running.endswith(" to now (still recording), 14 events")
        assert finished.endswith(', 7 events, only {"node_ids": [50]}, notes "after the fix"')

    @pytest.mark.parametrize("name", ["uavcan.node.Heartbeat.1.0", "uavcan.node.Heartbeat_1_0"])
    def test_a_type_by_either_spelling(self, cynitor, name):
        assert cynitor.call("lookup_dsdl_type", full_name=name) == (
            "uavcan.node.Heartbeat.1.0, a message type, fixed port-ID 7509\n\nuint32 uptime  # [second]\n")


class TestErrors:
    @pytest.mark.parametrize("answer, told", [
        ((404, {"error": "No data for subject 1620"}), "No data for subject 1620"),
        ((409, {"error": "The session listens only"}), "The session listens only"),
        ((503, {"error": "Event logger not available"}), "Event logger not available. get_status says"),
        ((401, {"error": "missing or invalid token"}), "CYNITOR_AUTH_TOKEN"),
        ((401, {"meta": {"rc": "error"}}), "is not Cynitor (HTTP 401)"),
        ((200, ["not", "Cynitor"]), "is not Cynitor (HTTP 200)"),
        (httpx2.ConnectError("refused"), "No answer from Cynitor (ConnectError)"),
    ])
    def test_the_agent_is_told_why(self, cynitor, answer, told):
        cynitor.answers["/api/registers/50"] = answer
        assert told in cynitor.call("get_node_registers", node_id=50)

    def test_a_cynitor_with_another_protocol_is_refused(self, cynitor):
        cynitor.answers["/api/status"] = {**ANSWERS["/api/status"], "protocol_version": "1.7.0"}
        assert '"1.7.0"' in cynitor.call("get_status")
        cynitor.answers["/api/status"] = {**ANSWERS["/api/status"], "protocol_version": "2.0.0"}
        assert "version 2.0.0 of its protocol" in cynitor.call("get_status")

    def test_the_token_stays_out_of_errors(self, cynitor):
        cynitor.answers["/api/status"] = httpx2.LocalProtocolError(f"Illegal header value b'Bearer {TOKEN}'")
        text = cynitor.call("get_status")
        assert "LocalProtocolError" in text and TOKEN not in text


def test_runs_over_stdio_as_a_client_starts_it():
    """The process itself, with no Cynitor to answer it."""
    async def run():
        adapter = StdioServerParameters(command=sys.executable, args=[str(ADAPTER / "server.py")],
                                        env={"CYNITOR_URL": "http://127.0.0.1:9"})
        async with Client(stdio_client(adapter)) as client:
            return await client.call_tool("get_status", {})
    assert "No answer from Cynitor" in asyncio.run(run()).content[0].text

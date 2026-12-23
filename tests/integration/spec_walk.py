#!/usr/bin/env python3
"""Integration test: a real server, on the simulated bus, answers as the specification in spec/ says.

Starts the server as api_walk.py does and takes it through the states it can
be in: idle, connected, decoding on demand, disconnected, replaying and only
listening. In each it sends every request of spec/openapi.yaml, with the token
that can only monitor, and compares the answer with what is described there: the
status, the content type and the body. The live stream stays open meanwhile, and
every message on it is compared with spec/asyncapi.yaml. The rules of
spec/README.md that no schema can hold are checked by name.

Run from the repository root (needs server/requirements.txt, which brings
PyYAML, and mcp_server/requirements.txt, which brings jsonschema):
    python3 tests/integration/spec_walk.py
"""

import asyncio
import json
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import aiohttp
import yaml
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from api_walk import TIMEOUT, Server, check, named_node

SPEC = Path(__file__).resolve().parents[2] / "spec"
TOKEN, MONITOR_TOKEN = "integration-test-token", "integration-test-monitor"
TEMPERATURE, UNTYPED = 1620, 1700  # subjects of the demo sensor: its registers name a type for the first only
TAKEN = 60  # the node-ID that two devices use one after the other


def load(name: str) -> dict:
    """A document of the specification, its references made absolute so that any part of it can be used alone."""
    text = (SPEC / name).read_text(encoding="utf-8")
    return yaml.safe_load(text.replace("$ref: '#/", f"$ref: '{name}#/").replace("$ref: './", "$ref: '"))


OPENAPI, ASYNCAPI = load("openapi.yaml"), load("asyncapi.yaml")
REGISTRY = Registry().with_resources([("openapi.yaml", DRAFT202012.create_resource(OPENAPI)),
                                      ("asyncapi.yaml", DRAFT202012.create_resource(ASYNCAPI))])
STREAM = {name: message["payload"] for name, message in ASYNCAPI["components"]["messages"].items()}
FORMATS = FormatChecker(formats=())


@FORMATS.checks("date-time", raises=ValueError)
def has_an_offset(value) -> bool:
    return not isinstance(value, str) or datetime.fromisoformat(value).tzinfo is not None


def differences(value, schema: dict) -> list[str]:
    """Where ``value`` is not as ``schema`` has it."""
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, registry=REGISTRY, format_checker=FORMATS)
    return [f"{error.json_path}: {error.message[:300]}" for error in validator.iter_errors(value)]


def get(server: Server, url: str, headers: dict | None = None) -> tuple[int, str, dict]:
    """(status, content type, body) of a GET; with the monitor token, unless other ``headers`` are given."""
    headers = {"Authorization": f"Bearer {MONITOR_TOKEN}"} if headers is None else headers
    try:
        response = urllib.request.urlopen(urllib.request.Request(server.base + url, headers=headers), timeout=30)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        return response.status, response.headers.get_content_type(), json.load(response)


def ask(server: Server, path: str, query: str = "", **ids) -> tuple[int, dict]:
    """(status, body) of a request of openapi.yaml, once the answer is found to be one that is described there."""
    ids = {"node_id": 50, "subject_id": TEMPERATURE, "full_name": "uavcan.node.Heartbeat.1.0", **ids}
    status, content_type, body = get(server, path.format(**ids) + query)
    responses = OPENAPI["paths"][path]["get"]["responses"]
    if str(status) not in responses and status not in (400, 401, 403):  # what README.md says any request may answer
        check(False, f"{path} answers {status}, which openapi.yaml does not have: {body}")
    response = responses.get(str(status), responses["default"])
    if "$ref" in response:
        response = OPENAPI["components"]["responses"][response["$ref"].rpartition("/")[2]]
    wrong = differences(body, response["content"][content_type]["schema"]) if content_type in response["content"] else [
        f"it is {content_type}"]
    if status >= 400 and body.get("status") != status:
        wrong.append(f"its status is {body.get('status')}")
    if wrong:
        check(False, f"{path} answers {status} as openapi.yaml has it: {wrong[:5]}")
    return status, body


def ask_all(server: Server, state: str, **ids) -> dict[str, tuple[int, dict]]:
    """What every request answers in this state."""
    answers = {path: ask(server, path, **{**ids, **({"subject_id": UNTYPED} if "guess" in path else {})})
               for path in OPENAPI["paths"]}
    check(True, f"{state}: all {len(answers)} requests answer as described, "
                f"{sum(status == 200 for status, _ in answers.values())} of them 200")
    return answers


class Stream:
    """An open live stream. Every message that comes is compared with asyncapi.yaml."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws

    async def send(self, kind: str, **members) -> None:
        message = {"type": kind, **members}
        check(not differences(message, STREAM[kind]), f"asyncapi.yaml lets a client send {message}")
        await self.ws.send_json(message)

    async def next(self) -> tuple[str, dict]:
        """(its name in asyncapi.yaml, the message)."""
        message = await self.ws.receive_json(timeout=TIMEOUT)
        if "type" in message:
            kind = next((name for name, schema in STREAM.items()
                         if schema.get("properties", {}).get("type") == {"const": message["type"]}), None)
        else:
            kind = "error" if "error" in message else "busMessage"
        if kind is None or (wrong := differences(message, STREAM[kind])):
            check(False, f"the stream sends what asyncapi.yaml has: {message} {kind and wrong}")
        return kind, message

    async def until(self, wanted: str, fits=lambda message: True, **members) -> dict:
        """The next message of this name that has these ``members`` and ``fits``."""
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            kind, message = await self.next()
            if kind == wanted and fits(message) and all(message.get(name) == value for name, value in members.items()):
                return message
        check(False, f"the stream sends a {wanted} with {members}")


async def walk(server: Server) -> None:
    check(bool(server.wait_until(lambda: get(server, "/api/status")[0] == 200)), "the server starts")
    version = ask(server, "/api/status")[1]["protocol_version"]
    readme = (SPEC / "README.md").read_text(encoding="utf-8")
    check(version == OPENAPI["info"]["version"] == ASYNCAPI["info"]["version"] and f"\nVersion {version}\n" in readme,
          f"the server speaks the version that the specification has: {version}")
    ask_all(server, "idle")

    async with aiohttp.ClientSession() as http:
        async with http.ws_connect(f"{server.base}/ws?token={MONITOR_TOKEN}") as ws:
            await while_connected(server, Stream(ws))
            await while_replaying(server, Stream(ws))
        async with http.ws_connect(f"{server.base}/ws", headers={"Authorization": f"Bearer {MONITOR_TOKEN}"}) as ws:
            await Stream(ws).until("metrics")
            check(True, "a stream opens with the token in a header too")

    connect(server, listen_only=True)
    check(ask(server, "/api/registers/{node_id}")[0] == 409, "only listening: it asks no node for its registers")


def connect(server: Server, **options) -> None:
    """Connect the simulated bus. The first time, a slow computer may take longer than the request waits."""
    server.wait_until(lambda: server.request("POST", "/api/can/connect", {"interface": "sim:classic", **options}))
    check(bool(server.wait_until(lambda: ask(server, "/api/status")[1]["status"] == "running")), f"it connects {options}")


def take_over_a_node_id(server: Server) -> None:
    """Have two devices on the bus that use the same node-ID, the second once the first is offline."""
    for name in ("spec.first", "spec.second"):
        test_id = server.request("POST", "/api/testnodes", {"name": name, "node_id": TAKEN})[1]["id"]
        for action, done in [("start", lambda node: node["name"] == name), ("stop", lambda node: node["has_disappeared"])]:
            server.request("POST", f"/api/testnodes/{test_id}/{action}", {})
            check(bool(server.wait_until(lambda: done(get(server, "/api/nodes")[2]["nodes"][str(TAKEN)]))),
                  f"node {TAKEN}, {name}: {action}")


async def while_connected(server: Server, stream: Stream) -> None:
    check((await stream.until("metrics"))["bus_utilization"] is None, "the stream is open while the server is idle")
    connect(server)
    message = await stream.until("busMessage", subject_id=TEMPERATURE)
    check("subject_rate" in message and "unit" in message["attributes"][0],
          f"the same stream has the bus's messages once it is connected: {message}")

    node_id = server.wait_until(lambda: named_node(server))[0]
    check(server.request("POST", "/api/recordings", {"name": "spec walk"})[0] == 201, "a recording starts")
    take_over_a_node_id(server)
    answers = ask_all(server, "connected", node_id=node_id)
    check({status for status, _ in answers.values()} == {200}, "that is every one of them")
    check(str(TEMPERATURE) in answers["/api/nodes"][1]["subject_types"], "the type of the temperature is known")
    gone = {key: node for key, node in answers["/api/nodes"][1]["nodes"].items() if not key.isdigit()}
    check([(key == f"uid:{node['unique_id_hex']}", node["name"], node["node_id"], node["last_node_id"])
           for key, node in gone.items()] == [(True, "spec.first", None, TAKEN)],
          f"a device whose node-ID another one took is under its unique-ID: {list(gone)}")

    for path, query, ids, expected in [
        ("/api/services/{node_id}", "", {"node_id": 99}, 404), ("/api/clients/{node_id}", "", {"node_id": 99}, 404),
        ("/api/latest/node/{node_id}", "", {"node_id": 99}, 404), ("/api/registers/{node_id}", "", {"node_id": 99}, 504),
        ("/api/latest/subject/{subject_id}", "", {"subject_id": 99}, 404),
        ("/api/subjects/{subject_id}/type-guesses", "", {}, 409),  # its type is known
        ("/api/dsdl/type/{full_name}", "", {"full_name": "no.Such.1.0"}, 404),
        ("/api/services/{node_id}", "", {"node_id": 128}, 400), ("/api/nodes/events", "?range=2h", {}, 400),
        ("/api/nodes/events", "?limit=0", {}, 400),
        ("/api/nodes/events", "?range=1h&types=first_seen,disappeared&limit=1", {}, 200),
        ("/api/nodes/{node_id}/history", "?range=1h&types=first_seen,disappeared&limit=1", {}, 200),
    ]:
        status, _ = ask(server, path, query, **ids)
        check(status == expected, f"{path.format(**{'node_id': node_id, 'subject_id': TEMPERATURE, **ids})}{query} "
                                  f"answers {status}")
    problem = OPENAPI["components"]["schemas"]["Problem"]
    for url, headers, expected in [("/api/status", {}, 401), ("/api/nothing", None, 404),
                                   ("/api/status", {"Origin": "https://example.org"}, 403)]:
        status, content_type, body = get(server, url, headers)
        check((status, content_type, differences(body, problem)) == (expected, "application/problem+json", []),
              f"{url} with {'the token' if headers is None else headers or 'no token'} answers {status}: {body}")

    await stream.send("ping")
    await stream.until("pong")
    await stream.ws.send_str("no JSON")
    await stream.until("error")
    await stream.send("filter", subject_ids=[TEMPERATURE])
    await stream.until("filterUpdated", filter={"subject_ids": [TEMPERATURE], "node_ids": None, "message_types": None})
    await stream.until("busMessage")  # which may have been on its way
    heard = [message["subject_id"] for kind, message in [await stream.next() for _ in range(30)] if kind == "busMessage"]
    check(set(heard) == {TEMPERATURE}, f"after `filter_updated` only its subject comes: {len(heard)} messages")
    await stream.send("filter")
    await stream.until("filterUpdated")

    recording = ask(server, "/api/recordings")[1]["recordings"][0]
    server.request("POST", f"/api/recordings/{recording['id']}/stop")  # it takes every subject, so all were decoded
    server.request("POST", "/api/decoding", {"on_demand": True})
    message = await stream.until("busMessage", subject_id=TEMPERATURE, undecoded=True)
    check(message["attributes"] == [], "decoding on demand: a subject that nobody watches comes undecoded")
    ask_all(server, "decoding on demand", node_id=node_id)
    await stream.send("watch", subject_ids=[TEMPERATURE])
    await stream.until("busMessage", lambda message: "undecoded" not in message, subject_id=TEMPERATURE)
    check(True, "decoded, once the client watches it")
    server.request("POST", "/api/decoding", {"on_demand": False})

    server.request("POST", "/api/can/disconnect")
    ask_all(server, "disconnected", node_id=node_id)
    await stream.until("metrics", lambda message: message["bus_utilization"] is None)
    check(True, "the stream is still open")


async def while_replaying(server: Server, stream: Stream) -> None:
    recording = ask(server, "/api/recordings")[1]["recordings"][0]["id"]
    server.request("POST", "/api/replay/start", {"recording_id": recording, "speed": 10})
    message = await stream.until("busMessage", replay=True)
    check("subject_rate" not in message, f"a replay's messages come instead: {message}")
    nodes = ask_all(server, "replaying")["/api/nodes"][1]
    check(bool(nodes["nodes"]) and "subject_types" not in nodes, "the nodes are those of the recording")
    ended = await stream.until("replayEnded")
    check(ended["recording_id"] == recording and ended["finished"], f"the replay's end is told: {ended}")
    closed = await stream.ws.receive(timeout=10)
    check((closed.type, stream.ws.close_code) == (aiohttp.WSMsgType.CLOSE, 1000), "then the server closes the stream")


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        server = Server(Path(tmp), [], token=TOKEN, monitor_token=MONITOR_TOKEN)
        try:
            asyncio.run(walk(server))
        finally:
            server.stop()
    print("All checks passed")


if __name__ == "__main__":
    main()

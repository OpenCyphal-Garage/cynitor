"""Tests for saved sequences (sequences.py): what a sequence may hold, where it is kept, and a run on a node.

The run is driven against a fake node, its registers and commands, as it sees them through the scanner;
the scanner's own register checks are tested in test_scanner_registers.py, and a run on the real stack in
tests/integration/hub_session.py.
"""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import sequences
from node_info import NodeInfo
from scanner_registers import RegisterNotApplied
from sequences import (MAX_SEQUENCES, MAX_STEPS, SequenceRunner, SequenceStore, UnknownSequence,
                       _back_from_restart, normalize_definition)

UID = "ab" * 16
RESTART, STORE = 65535, 65530
COMMAND = "uavcan.node.ExecuteCommand_1_3"


def online(node_id: int) -> NodeInfo:
    node = NodeInfo(node_id=node_id)
    node.has_appeared = node.registered = True
    node._last_seen_mono = time.monotonic()
    return node


class Device:
    """A node, as a run sees it through the scanner: its registers and the commands it answers.

    ``registers``: {name: (type, value as text, writable)}. ``statuses``: what it answers a command with
    (0, success, unless given). Told to restart it starts its uptime over, or comes back on ``moves_to``."""

    def __init__(self, registers=None, statuses=None, restarts=True, moves_to=None):
        self.registers = dict(registers or {"gain": ("natural16", "1", True), "label": ("string", "", True),
                                            "serial": ("natural32", "7", False)})
        self.statuses = dict(statuses or {})
        self.restarts, self.moves_to = restarts, moves_to
        self.sent: list[tuple] = []   # (what, node-ID, ...) of each write and call, in order
        self.session = SimpleNamespace(scanner=self, registered_nodes={42}, event_logger=None)
        self.all_nodes = {42: online(42)}
        self._prev_uptime = {42: 1000}
        self.located = {UID: 42}
        self.identity_map = SimpleNamespace(get_nid=self.located.get)
        request = SimpleNamespace(_MODEL_=SimpleNamespace(attributes=[SimpleNamespace(name="command"),
                                                                      SimpleNamespace(name="parameter")]))
        self.service_metadata = {(42, 435): {"namespace": "uavcan.node", "service_name": "ExecuteCommand_1_3"}}
        self.service_clients = {(42, 435): SimpleNamespace(dtype=SimpleNamespace(Request=request))}

    def _get_node_unique_id_hex(self, node_id):
        return UID

    async def read_register(self, node_id, name):
        kind, value, writable = self.registers.get(name, ("empty", "N/A", False))
        return {"register_name": name, "value": value, "type": kind,
                "access": "read-write" if writable else "read-only", "held": value}

    def check_register_write(self, node_id, name, held_type, mutable, reg_type, value):
        if held_type == "empty":
            raise ValueError(f"Node {node_id} has no register '{name}'")
        if not mutable:
            raise ValueError(f"Register '{name}' is read-only")
        self._check_register_type(reg_type, held_type)

    @staticmethod
    def _check_register_type(reg_type, held_type):
        if reg_type != held_type:
            raise ValueError(f"Type mismatch: expected '{held_type}', got '{reg_type}'")

    @staticmethod
    def _register_value(reg_type, value):
        if reg_type != "string" and not value.isdigit():
            raise ValueError(f"Invalid value '{value}' for type '{reg_type}'")

    @staticmethod
    def _holds(reg_type, written, read_back):
        return written == read_back

    @staticmethod
    def _build_request(client, service_type, attributes):
        if not isinstance(attributes.get("command", {}).get("value", 0), int):
            raise ValueError("Error processing attribute command")

    async def set_register(self, node_id, name, value, reg_type):
        self.sent.append(("write", node_id, name, value))
        self.registers[name] = (reg_type, value, True)
        return int(value) if value.isdigit() else value

    async def make_service_call(self, node_id, service_id, service_type, attributes):
        command = attributes["command"]["value"]
        self.sent.append(("call", node_id, command))
        status = self.statuses.get(command, 0)
        if command == RESTART and status == 0 and self.restarts:
            asyncio.get_running_loop().call_later(0.05, self._restarted, node_id)
        return json.dumps({"status": status, "output": ""})

    def _restarted(self, node_id):
        """Back from a restart: a heartbeat with its uptime started over, or on another node-ID."""
        if self.moves_to is None:
            self._prev_uptime[node_id] = 0
            self.all_nodes[node_id]._last_seen_mono = time.monotonic()
            return
        self.all_nodes[node_id] = NodeInfo(node_id=node_id)  # its state went with it (_migrate_node_state)
        self.all_nodes[self.moves_to] = online(self.moves_to)
        self.located[UID] = self.moves_to
        self.session.registered_nodes.add(self.moves_to)


async def run_on(device, steps, node_id=42, name="Setup"):
    runner = SequenceRunner()
    runner.start(device.session, node_id, normalize_definition({"name": name, "steps": steps}), "10.0.0.5")
    await asyncio.wait_for(runner._task, timeout=5)
    return runner.view()


def write(register="gain", value="5", reg_type="natural16"):
    return {"do": "write", "register": register, "type": reg_type, "value": value}


def call(command, **more):
    return {"do": "call", "service_id": 435, "type": COMMAND, "attributes": {"command": {"value": command}}, **more}


class TestDefinition:
    def test_a_sequence_is_kept_as_given_its_numbers_as_text(self):
        assert normalize_definition({"name": " ESC setup ", "id": "ignored", "steps": [
            {"do": "write", "register": "uavcan.sub.setpoint.id", "type": "natural16", "value": 1500},
            {"do": "read", "register": "uavcan.sub.setpoint.id", "expect": "1500"},
            call(STORE),
            {"do": "restart"},
        ]}) == {"name": "ESC setup", "steps": [
            {"do": "write", "register": "uavcan.sub.setpoint.id", "type": "natural16", "value": "1500"},
            {"do": "read", "register": "uavcan.sub.setpoint.id", "expect": "1500"},
            # A command the node refuses is answered too: only success counts, unless told otherwise.
            {**call(STORE), "expect": {"status": 0}},
            {"do": "restart"},
        ]}

    def test_another_call_checks_its_answer_only_where_told(self):
        get_info = {"do": "call", "service_id": 430, "type": "uavcan.node.GetInfo_1_0"}
        assert normalize_definition({"name": "x", "steps": [get_info]})["steps"] == [
            {**get_info, "attributes": {}, "expect": {}}]
        assert normalize_definition({"name": "x", "steps": [call(RESTART, expect={})]})["steps"][0]["expect"] == {}
        padded = normalize_definition({"name": "x", "steps": [{**call(STORE), "type": f" {COMMAND} "}]})["steps"][0]
        assert (padded["type"], padded["expect"]) == (COMMAND, {"status": 0})

    @pytest.mark.parametrize("definition, error", [
        ([], "A sequence is an object"),
        ({"name": " ", "steps": [{"do": "restart"}]}, "name: 1 to 64 characters"),
        ({"name": "x" * 65, "steps": [{"do": "restart"}]}, "name: 1 to 64 characters"),
        ({"name": "x", "steps": []}, f"steps: a list of 1 to {MAX_STEPS}"),
        ({"name": "x", "steps": [{"do": "restart"}] * (MAX_STEPS + 1)}, f"steps: a list of 1 to {MAX_STEPS}"),
        ({"name": "x", "steps": [{"do": "wrte"}]}, r"steps\[0\].do: write, read, call or restart"),
        ({"name": "x", "steps": ["restart"]}, r"steps\[0\].do"),
        ({"name": "x", "steps": [{"do": "write", "register": "gain", "type": "natural16"}]},
         r"steps\[0\]: a write step needs value"),
        ({"name": "x", "steps": [{"do": "read", "register": "gain", "valeu": "5"}]},
         r"steps\[0\]: a read step has no valeu"),
        ({"name": "x", "steps": [{"do": "restart", "node_id": 43}]}, r"steps\[0\]: a restart step has no node_id"),
        ({"name": "x", "steps": [write(reg_type="uint16")]}, r"steps\[0\].type: a register type"),
        ({"name": "x", "steps": [write(register="")]}, r"steps\[0\].register: a register's name, 1 to 255 bytes"),
        ({"name": "x", "steps": [write(register="r" * 256)]}, r"steps\[0\].register"),
        ({"name": "x", "steps": [write(value=True)]}, r"steps\[0\].value: text"),
        ({"name": "x", "steps": [{**call(STORE), "service_id": 512}]}, r"steps\[0\].service_id: 0 to 511"),
        ({"name": "x", "steps": [{**call(STORE), "service_id": True}]}, r"steps\[0\].service_id"),
        ({"name": "x", "steps": [{**call(STORE), "type": ""}]}, r"steps\[0\].type: the service's type"),
        ({"name": "x", "steps": [{**call(STORE), "attributes": {"command": STORE}}]},
         r"steps\[0\].attributes: the request's fields"),
        ({"name": "x", "steps": [call(STORE, expect=[0])]}, r"steps\[0\].expect"),
    ])
    def test_what_is_wrong_is_named(self, definition, error):
        with pytest.raises(ValueError, match=error):
            normalize_definition(definition)


class TestStore:
    def test_sequences_are_kept_changed_and_deleted_across_restarts(self, tmp_path):
        path = tmp_path / "sequences.json"
        store = SequenceStore(path)
        assert store.list() == [] and not path.exists()
        first = store.add(normalize_definition({"name": "One", "steps": [{"do": "restart"}]}))
        second = store.add(normalize_definition({"name": "Two", "steps": [write()]}))
        assert len(first["id"]) == 8 and first["id"] != second["id"]
        store.replace(first["id"], normalize_definition({"name": "One, again", "steps": [write("label", "x", "string")]}))
        store.delete(second["id"])
        assert SequenceStore(path).list() == [{"id": first["id"], "name": "One, again",
                                               "steps": [write("label", "x", "string")]}]
        assert json.loads(path.read_text())["version"] == 1

    def test_unknown_ids_and_the_limit_are_said(self, tmp_path):
        store = SequenceStore(tmp_path / "sequences.json")
        with pytest.raises(UnknownSequence):
            store.replace("nope", normalize_definition({"name": "x", "steps": [{"do": "restart"}]}))
        with pytest.raises(UnknownSequence):
            store.delete("nope")
        for n in range(MAX_SEQUENCES):
            store.add(normalize_definition({"name": f"n{n}", "steps": [{"do": "restart"}]}))
        with pytest.raises(RuntimeError, match=f"up to {MAX_SEQUENCES} sequences"):
            store.add(normalize_definition({"name": "one too many", "steps": [{"do": "restart"}]}))

    def test_a_file_edited_by_hand_loses_only_what_is_wrong_in_it(self, tmp_path, caplog):
        path = tmp_path / "sequences.json"
        path.write_text(json.dumps({"version": 1, "sequences": [
            {"id": "aaaa0001", "name": "Good", "steps": [{"do": "restart"}]},
            {"id": "aaaa0002", "name": "Bad", "steps": [{"do": "reboot"}]},
            {"name": "No id", "steps": [{"do": "restart"}]}]}))
        assert [s["name"] for s in SequenceStore(path).list()] == ["Good"]
        path.write_text("{not json")
        assert SequenceStore(path).list() == []
        assert "Could not read the sequences" in caplog.text


class TestRun:
    async def test_the_steps_go_in_order_and_each_says_what_came_of_it(self):
        device = Device()
        run = await run_on(device, [write(), {"do": "read", "register": "gain", "expect": "5"}, call(STORE),
                                    {"do": "restart"}, {"do": "read", "register": "label"}])
        assert run["state"] == "done" and run["error"] is None and run["ended_unix"] >= run["started_unix"]
        assert [s["status"] for s in run["steps"]] == ["ok"] * 5
        assert [s["detail"] for s in run["steps"][:3]] == ["holds 5", "holds 5", "answered status 0"]
        assert run["steps"][3]["detail"].startswith("back after ") and run["steps"][4]["detail"] == 'holds ""'
        assert device.sent == [("write", 42, "gain", "5"), ("call", 42, STORE), ("call", 42, RESTART)]

    @pytest.mark.parametrize("step, problem", [
        (write("gian"), "Node 42 has no register 'gian'"),
        (write("serial", "8", "natural32"), "Register 'serial' is read-only"),
        (write("label", "5"), "Type mismatch: expected 'string', got 'natural16'"),
        ({"do": "read", "register": "gian"}, "Node 42 has no register 'gian'"),
        ({"do": "read", "register": "gain", "expect": "five"}, "Invalid value 'five' for type 'natural16'"),
        ({"do": "call", "service_id": 400, "type": "my.Service_1_0"}, "Node 42 serves no service 400"),
        ({"do": "call", "service_id": 435, "type": "uavcan.node.GetInfo_1_0"},
         f"Service 435 of node 42 is {COMMAND}, not uavcan.node.GetInfo_1_0"),
        ({**call(STORE), "attributes": {"comand": {"value": STORE}}}, f"{COMMAND} has no request field comand"),
        ({**call(STORE), "attributes": {"command": {"value": "store"}}}, "Error processing attribute command"),
    ])
    async def test_nothing_is_sent_when_any_step_could_not_be(self, step, problem):
        device = Device()
        run = await run_on(device, [write(), step])
        assert device.sent == []
        assert [s["status"] for s in run["steps"]] == ["skipped", "failed"] and run["steps"][1]["detail"] == problem
        assert run["state"] == "failed" and run["error"] == f"Step 2: {problem}. Nothing was sent"

    async def test_a_node_that_cannot_be_restarted_is_said_before_anything_is_sent(self):
        device = Device()
        device.service_clients.clear()
        run = await run_on(device, [write(), {"do": "restart"}])
        assert device.sent == [] and run["steps"][1]["detail"] == (
            "Node 42 serves no uavcan.node.ExecuteCommand: it cannot be restarted")

    async def test_the_first_step_that_fails_ends_the_run(self):
        device = Device(statuses={STORE: 3})
        run = await run_on(device, [write(), call(STORE), write("gain", "6")])
        assert [s["status"] for s in run["steps"]] == ["ok", "failed", "skipped"]
        assert run["error"] == "Step 2: answered status 3, not status 0"
        assert device.sent == [("write", 42, "gain", "5"), ("call", 42, STORE)]

    async def test_a_check_says_what_the_register_holds_instead(self):
        run = await run_on(Device(), [{"do": "read", "register": "label", "expect": "left"}])
        assert run["steps"][0]["detail"] == 'holds "", not "left"'

    async def test_a_write_the_node_keeps_its_own_value_for_or_does_not_answer(self):
        device = Device()
        device.set_register = AsyncMock(side_effect=RegisterNotApplied("Node 42 did not take the value: 'gain' holds 1"))
        assert (await run_on(device, [write()]))["steps"][0]["detail"] == "Node 42 did not take the value: 'gain' holds 1"
        device.set_register = AsyncMock(return_value=None)
        assert (await run_on(device, [write()]))["steps"][0]["detail"] == (
            "No answer: the node may or may not have taken the value")

    async def test_a_restart_the_node_refuses_fails(self):
        run = await run_on(Device(statuses={RESTART: 3}), [{"do": "restart"}])
        assert run["steps"][0]["detail"] == "Node 42 did not restart: it answered status 3"

    async def test_a_node_that_just_started_runs_a_moment_before_it_is_restarted(self):
        device = Device()
        device._prev_uptime[42] = 0  # restarted now, it would say 0 again, as if it had not been
        asyncio.get_running_loop().call_later(0.3, device._prev_uptime.update, {42: 2})
        assert (await run_on(device, [{"do": "restart"}]))["state"] == "done"

    async def test_a_node_that_does_not_count_its_uptime_is_restarted_too(self, monkeypatch):
        monkeypatch.setattr(sequences, "SETTLE_TIMEOUT_S", 0.2)
        monkeypatch.setattr(sequences, "RESTART_TIMEOUT_S", 0.2)
        device = Device()
        device._prev_uptime[42] = 0
        await run_on(device, [{"do": "restart"}])
        assert device.sent == [("call", 42, RESTART)]

    async def test_a_restart_left_unanswered_is_waited_out(self):
        device = Device()
        answered = device.make_service_call

        async def gone_before_answering(*args):
            await answered(*args)
            raise asyncio.TimeoutError()
        device.make_service_call = gone_before_answering
        assert (await run_on(device, [{"do": "restart"}]))["state"] == "done"

    async def test_a_node_that_does_not_come_back_fails_in_time(self, monkeypatch):
        monkeypatch.setattr(sequences, "RESTART_TIMEOUT_S", 0.3)
        run = await run_on(Device(restarts=False), [{"do": "restart"}, write()])
        assert [s["status"] for s in run["steps"]] == ["failed", "skipped"]
        assert run["steps"][0]["detail"] == "Node 42 was not back, its registers read, within 0 s"

    async def test_a_device_back_on_another_node_id_is_followed_there(self):
        device = Device(moves_to=43)
        run = await run_on(device, [write("gain", "43"), {"do": "restart"}, write("gain", "6")])
        assert run["state"] == "done" and run["node_id"] == 43
        assert run["steps"][1]["detail"].endswith(", on node 43") and run["steps"][1]["result"] == 43
        assert device.sent[-1] == ("write", 43, "gain", "6")

    async def test_stop_ends_the_run_where_it_is(self):
        device = Device(restarts=False)
        runner = SequenceRunner()
        runner.start(device.session, 42, normalize_definition({"name": "x", "steps": [
            {"do": "restart"}, write()]}), None)
        await asyncio.sleep(0.1)  # waiting for the node to come back
        run = await runner.stop()
        assert run["state"] == "stopped" and run["error"] == "Stopped"
        assert [s["status"] for s in run["steps"]] == ["stopped", "skipped"]
        assert device.sent == [("call", 42, RESTART)] and not runner.running

    async def test_a_run_stopped_before_its_first_step_ends_too(self):
        # As by a disconnect straight after the run was asked for: its task never began.
        device = Device()
        runner = SequenceRunner()
        runner.start(device.session, 42, normalize_definition({"name": "x", "steps": [write()]}), None)
        run = await runner.stop("CAN was disconnected")
        assert (run["state"], run["error"]) == ("stopped", "CAN was disconnected") and run["ended_unix"]
        assert [s["status"] for s in run["steps"]] == ["skipped"] and device.sent == []

    async def test_one_run_at_a_time(self):
        device = Device(restarts=False)
        runner = SequenceRunner()
        sequence = normalize_definition({"name": "x", "steps": [{"do": "restart"}]})
        runner.start(device.session, 42, sequence, None)
        with pytest.raises(RuntimeError, match="'x' runs on node 42: stop it first"):
            runner.start(device.session, 42, sequence, None)
        await runner.stop()

    @pytest.mark.parametrize("change, node_id, unique_id, error", [
        (lambda d: None, 99, None, "No node 99 has been seen on the bus"),
        (lambda d: setattr(d.all_nodes[42], "has_disappeared", True), 42, None, "Node 42 is offline"),
        (lambda d: d.session.registered_nodes.clear(), 42, None, "Node 42's registers are not read yet"),
        (lambda d: setattr(d.all_nodes[42], "registered", False), 42, None, "Node 42's registers are not read yet"),
        (lambda d: None, 42, "cd" * 16, f"Node 42 is another device now \\(unique-ID {UID}\\)"),
    ])
    async def test_a_run_is_refused_for_a_node_it_could_not_be_sure_of(self, change, node_id, unique_id, error):
        device = Device()
        device.all_nodes[99] = NodeInfo(node_id=99)
        change(device)
        with pytest.raises((LookupError, RuntimeError), match=error):
            SequenceRunner().start(device.session, node_id, normalize_definition(
                {"name": "x", "steps": [write()]}), None, unique_id)
        assert device.sent == []

    async def test_its_writes_and_calls_are_noted_with_the_sequences_name(self):
        device = Device()
        device.session.event_logger = SimpleNamespace(log_node_event=AsyncMock())
        await run_on(device, [write(), call(STORE)], name="ESC setup")
        rows = [c.args for c in device.session.event_logger.log_node_event.await_args_list]
        assert [(node_id, kind, detail["status"], detail["client"], detail["sequence"])
                for node_id, kind, detail in rows] == [
            (42, "register_write", "ok", "10.0.0.5", "ESC setup"), (42, "service_call", "ok", "10.0.0.5", "ESC setup")]


class TestBackFromRestart:
    """Whether the device a restart was sent to is back: by its uptime, or on another node-ID."""

    def state(self, uptime, seconds_since):
        device = Device()
        device._prev_uptime[42] = uptime
        seen_before = device.all_nodes[42]._last_seen_mono - seconds_since
        return device, seen_before

    @pytest.mark.parametrize("before, uptime, seconds_since, back", [
        (1000, 0, 1.0, True),      # started over
        (1000, 1001, 1.0, False),  # counted on: no restart
        (0, 0, 3.0, True),         # restarted right after it started: 0 s, where 3 s were due
        (0, 3, 3.0, False),
        (5, 4, 0.5, True),
    ])
    def test_by_its_uptime(self, before, uptime, seconds_since, back):
        device, seen_before = self.state(uptime, seconds_since)
        assert _back_from_restart(device.session, UID, 42, before, seen_before) == (42 if back else None)

    def test_not_before_a_heartbeat_since_the_command(self):
        device, _ = self.state(0, 0)
        assert _back_from_restart(device.session, UID, 42, 1000, device.all_nodes[42]._last_seen_mono) is None

    @pytest.mark.parametrize("moves_to", [43, 0])
    def test_on_another_node_id_once_registered_there(self, moves_to):
        device, seen_before = self.state(1000, 0)
        device.moves_to = moves_to
        device._restarted(42)
        assert _back_from_restart(device.session, UID, 42, 1000, seen_before) == moves_to
        device.session.registered_nodes.discard(moves_to)
        assert _back_from_restart(device.session, UID, 42, 1000, seen_before) is None

    def test_not_while_offline_or_unregistered(self):
        device, seen_before = self.state(0, 1.0)
        device.all_nodes[42].has_disappeared = True
        assert _back_from_restart(device.session, UID, 42, 1000, seen_before) is None
        device.all_nodes[42].has_disappeared = False
        device.session.registered_nodes.clear()  # gone and back: registered again shortly
        assert _back_from_restart(device.session, UID, 42, 1000, seen_before) is None

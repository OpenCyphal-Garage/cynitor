"""Sequences: register writes and reads, service calls and restarts, saved to run on a node in a row,
so that setting a node up (commissioning it) is the same each time, not clicked through by hand.

They are kept in the data folder (sequences.json) and run through the API (api_sequences.py). Before
the first step is sent, every register and service a run names is looked up on the node: a register
it lacks, a read-only one, one of another type, a value that does not fit, a service it lacks or
serves as another type, a request field the service has none of, and nothing is sent. Then the steps
go one at a time; the first that fails ends the run, and the rest are not sent. Nothing is undone.
Each write and call is noted in the node's history as the API's are, with the sequence's name.

One run at a time, kept in memory with each step's outcome; stop() ends it, and so does a disconnect.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any, Optional

from api_helpers import MAX_SERVICE_ID
from api_nodes import call_service_noted, write_register_noted

logger = logging.getLogger(__name__)

MAX_SEQUENCES = 50
MAX_STEPS = 100
MAX_NAME_CHARS = 64
MAX_REGISTER_NAME_BYTES = 255   # uavcan.register.Name
RESTART_TIMEOUT_S = 30.0        # for a restarted node to be back, its registers read again
EXECUTE_COMMAND_ID = 435        # uavcan.node.ExecuteCommand's fixed service-ID
COMMAND_RESTART = 65535         # its COMMAND_RESTART
# A heartbeat's uptime is in whole seconds, by the node's own clock: how far it may fall short of the
# time that passed between two heartbeats, the node not having restarted.
UPTIME_SLACK_S = 2.0
SETTLE_TIMEOUT_S = 4.0          # for a node to have run that long before it is restarted; some do not count

REGISTER_TYPES = frozenset({
    "string", "unstructured", "bit", "integer64", "integer32", "integer16", "integer8",
    "natural64", "natural32", "natural16", "natural8", "real64", "real32", "real16"})

# Each kind of step: the fields it needs, and those it may have, besides "do".
_STEP_FIELDS: dict[str, tuple[set[str], set[str]]] = {
    "write": ({"register", "type", "value"}, set()),
    "read": ({"register"}, {"type", "expect"}),
    "call": ({"service_id", "type"}, {"attributes", "expect"}),
    "restart": (set(), set()),
}


class UnknownSequence(LookupError):
    """No sequence has that id."""


def normalize_definition(raw: Any) -> dict:
    """A sequence as it is kept and run, ``{name, steps}``; ValueError naming the field that is wrong.
    Other fields (a sequence's ``id``, a run's ``node_id``) are left to the caller."""
    if not isinstance(raw, dict):
        raise ValueError("A sequence is an object: {name, steps}")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_NAME_CHARS:
        raise ValueError(f"name: 1 to {MAX_NAME_CHARS} characters")
    steps = raw.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise ValueError(f"steps: a list of 1 to {MAX_STEPS}")
    return {"name": name.strip(), "steps": [_normalize_step(step, f"steps[{i}]") for i, step in enumerate(steps)]}


def _normalize_step(raw: Any, path: str) -> dict:
    do = raw.get("do") if isinstance(raw, dict) else None
    if do not in _STEP_FIELDS:
        raise ValueError(f"{path}.do: write, read, call or restart")
    needed, optional = _STEP_FIELDS[do]
    fields = set(raw) - {"do"}
    if missing := needed - fields:
        raise ValueError(f"{path}: a {do} step needs {', '.join(sorted(missing))}")
    if unknown := fields - needed - optional:
        raise ValueError(f"{path}: a {do} step has no {', '.join(sorted(unknown))}")
    step: dict[str, Any] = {"do": do}
    if do in ("write", "read"):
        name = raw["register"]
        if not isinstance(name, str) or not name or len(name.encode("utf-8")) > MAX_REGISTER_NAME_BYTES:
            raise ValueError(f"{path}.register: a register's name, 1 to {MAX_REGISTER_NAME_BYTES} bytes")
        step["register"] = name
        if "type" in raw:
            if raw["type"] not in REGISTER_TYPES:
                raise ValueError(f"{path}.type: a register type, such as natural16, real32 or string")
            step["type"] = raw["type"]
        for key in ("value", "expect"):
            if key in raw:
                step[key] = _text(raw[key], f"{path}.{key}")
    elif do == "call":
        service_id, service_type = raw["service_id"], raw["type"]
        if not isinstance(service_id, int) or isinstance(service_id, bool) or not 0 <= service_id <= MAX_SERVICE_ID:
            raise ValueError(f"{path}.service_id: 0 to {MAX_SERVICE_ID}")
        if not isinstance(service_type, str) or not service_type.strip():
            raise ValueError(f"{path}.type: the service's type as the node serves it, "
                             "such as uavcan.node.ExecuteCommand_1_3")
        service_type = service_type.strip()
        attributes = raw.get("attributes", {})
        if not isinstance(attributes, dict) or not all(isinstance(v, dict) for v in attributes.values()):
            raise ValueError(f"{path}.attributes: the request's fields, each {{\"value\": ...}}, "
                             "as POST /api/services/{node_id}/{service_id}/call takes them")
        # A command a node refuses is answered too, with its status: by default only 0 (success) counts.
        expect = raw.get("expect", {"status": 0} if service_type.startswith("uavcan.node.ExecuteCommand") else {})
        if not isinstance(expect, dict):
            raise ValueError(f"{path}.expect: the answer's fields and the values they must have")
        step.update(service_id=service_id, type=service_type, attributes=attributes, expect=expect)
    return step


def _text(value: Any, path: str) -> str:
    """A value as typed: text, or a number made text."""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    raise ValueError(f"{path}: text, as typed in the dashboard (\"1500\", \"0.5\", \"1, 2, 3\")")


class SequenceStore:
    """The sequences, kept in ``path``."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._sequences: dict[str, dict] = self._load()

    def _load(self) -> dict[str, dict]:
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.warning("Could not read the sequences from %s: %s", self.path, exc)
            return {}
        sequences = {}
        for entry in saved.get("sequences", []) if isinstance(saved, dict) else []:
            try:
                sequences[str(entry["id"])] = {"id": str(entry["id"]), **normalize_definition(entry)}
            except (KeyError, TypeError, ValueError) as exc:  # edited by hand, say: the others still load
                logger.warning("A sequence in %s is left out: %s", self.path, exc)
        return sequences

    def _save(self, sequences: dict[str, dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        partial = self.path.with_name(f".{self.path.name}.part")
        partial.write_text(json.dumps({"version": 1, "sequences": list(sequences.values())}, indent=1),
                           encoding="utf-8")
        os.replace(partial, self.path)

    def list(self) -> list[dict]:
        return list(self._sequences.values())

    def _sequence(self, seq_id: str) -> dict:
        try:
            return self._sequences[seq_id]
        except KeyError:
            raise UnknownSequence(f"There is no sequence {seq_id}") from None

    def add(self, definition: dict) -> dict:
        """Keep a new sequence (normalize_definition's); RuntimeError at the limit."""
        if len(self._sequences) >= MAX_SEQUENCES:
            raise RuntimeError(f"There can be up to {MAX_SEQUENCES} sequences; delete one first")
        seq_id = secrets.token_hex(4)
        while seq_id in self._sequences:
            seq_id = secrets.token_hex(4)
        return self._keep({"id": seq_id, **definition})

    def replace(self, seq_id: str, definition: dict) -> dict:
        self._sequence(seq_id)
        return self._keep({"id": seq_id, **definition})

    def _keep(self, sequence: dict) -> dict:
        self._save({**self._sequences, sequence["id"]: sequence})
        self._sequences[sequence["id"]] = sequence
        return sequence

    def delete(self, seq_id: str) -> None:
        self._sequence(seq_id)
        remaining = {k: v for k, v in self._sequences.items() if k != seq_id}
        self._save(remaining)
        self._sequences = remaining


class SequenceRunner:
    """Runs a sequence on a node in the background, one at a time. ``run`` is the latest run, kept until
    the next starts: its ``state`` is checking, running, done, failed or stopped, and each step has a
    ``status`` (pending, running, ok, failed, skipped or stopped), a ``detail`` and a ``result``."""

    def __init__(self) -> None:
        self.run: Optional[dict] = None
        self._task: Optional[asyncio.Task] = None
        self._stop_reason = "Stopped"

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def view(self) -> Optional[dict]:
        return copy.deepcopy(self.run)

    def start(self, session, node_id: int, sequence: dict, client: Optional[str],
              unique_id: Optional[str] = None) -> dict:
        """Start ``sequence`` (normalize_definition's) on ``node_id`` and give the run. RuntimeError while
        another runs, or the node is offline, its registers not read yet, or another device than the one
        ``unique_id`` names; LookupError for a node never seen."""
        if self.running and self.run is not None:
            raise RuntimeError(f"{self.run['name']!r} runs on node {self.run['node_id']}: stop it first")
        scanner = session.scanner
        node = scanner.all_nodes.get(node_id)
        if node is None or not node.has_appeared:
            raise LookupError(f"No node {node_id} has been seen on the bus")
        if node.has_disappeared:
            raise RuntimeError(f"Node {node_id} is offline")
        if not node.registered or node_id not in session.registered_nodes:
            raise RuntimeError(f"Node {node_id}'s registers are not read yet: try again in a moment")
        device = scanner._get_node_unique_id_hex(node_id)
        if unique_id is not None and unique_id.lower() != device:
            raise RuntimeError(f"Node {node_id} is another device now (unique-ID {device}): nothing was sent")
        self.run = {
            "name": sequence["name"], "node_id": node_id, "unique_id": device, "client": client,
            "state": "checking", "error": None, "started_unix": time.time(), "ended_unix": None,
            "steps": [{**step, "status": "pending", "detail": None, "result": None} for step in sequence["steps"]],
        }
        self._stop_reason = "Stopped"
        self._task = asyncio.get_running_loop().create_task(self._run(session, self.run))
        logger.info("Sequence %r runs on node %d", sequence["name"], node_id)
        return copy.deepcopy(self.run)

    async def stop(self, reason: str = "Stopped") -> Optional[dict]:
        """End the run, if one is going. The step it was at may have been sent; the rest are not."""
        task = self._task
        if task is not None and not task.done():
            self._stop_reason = reason
            task.cancel()
            await asyncio.wait([task])
            if self.run is not None and self.run["ended_unix"] is None:  # cancelled before its first step
                self._end(self.run, "stopped", reason)
        return self.view()

    async def _run(self, session, run: dict) -> None:
        steps = run["steps"]
        try:
            for number, step in enumerate(steps, 1):
                problem = await _check(session.scanner, run["node_id"], step)
                if problem:
                    step.update(status="failed", detail=problem)
                    self._end(run, "failed", f"Step {number}: {problem}. Nothing was sent")
                    return
            run["state"] = "running"
            by = {"client": run["client"], "sequence": run["name"]}  # for the node's history
            for number, step in enumerate(steps, 1):
                step["status"] = "running"
                problem = await _send(session, run, step, by)
                if problem:
                    step.update(status="failed", detail=problem)
                    self._end(run, "failed", f"Step {number}: {problem}")
                    return
                step["status"] = "ok"
            self._end(run, "done", None)
        except asyncio.CancelledError:
            for step in steps:
                if step["status"] == "running":
                    step["status"] = "stopped"
            self._end(run, "stopped", self._stop_reason)
            raise
        except Exception as exc:
            logger.error("Sequence %r failed: %s", run["name"], exc, exc_info=True)
            for step in steps:
                if step["status"] == "running":
                    step.update(status="failed", detail=str(exc))
            self._end(run, "failed", str(exc))

    @staticmethod
    def _end(run: dict, state: str, error: Optional[str]) -> None:
        for step in run["steps"]:
            if step["status"] == "pending":
                step["status"] = "skipped"
        run.update(state=state, error=error, ended_unix=time.time())
        logger.info("Sequence %r on node %d: %s%s", run["name"], run["node_id"], state, f" ({error})" if error else "")


async def _check(scanner, node_id: int, step: dict) -> Optional[str]:
    """Why ``step`` cannot be sent to the node, found without changing anything there; None if it can."""
    kind = step["do"]
    if kind in ("write", "read"):
        name = step["register"]
        entry = await scanner.read_register(node_id, name)
        if entry is None:
            return f"Node {node_id} did not answer a read of register '{name}'"
        try:
            if kind == "write":
                scanner.check_register_write(node_id, name, entry["type"], entry["access"] == "read-write",
                                             step["type"], step["value"])
            elif entry["type"] == "empty":
                return f"Node {node_id} has no register '{name}'"
            else:
                if "type" in step:
                    scanner._check_register_type(step["type"], entry["type"])
                if "expect" in step:
                    scanner._register_value(entry["type"], step["expect"])  # a value the register can hold
        except ValueError as exc:
            return str(exc)
        return None
    service_id = step.get("service_id", EXECUTE_COMMAND_ID)  # a restart is a command
    meta = scanner.service_metadata.get((node_id, service_id))
    client = scanner.service_clients.get((node_id, service_id))
    if not meta or meta.get("unavailable") or client is None:
        what = "uavcan.node.ExecuteCommand: it cannot be restarted" if kind == "restart" else f"service {service_id}"
        return f"Node {node_id} serves no {what}"
    if kind == "restart":
        return None
    served = f"{meta['namespace']}.{meta['service_name']}"
    if served != step["type"]:
        return f"Service {service_id} of node {node_id} is {served}, not {step['type']}"
    # A field the request has none of would be left out, and the request sent all the same.
    unknown = set(step["attributes"]) - {attribute.name for attribute in client.dtype.Request._MODEL_.attributes}
    if unknown:
        return f"{served} has no request field {', '.join(sorted(unknown))}"
    try:
        scanner._build_request(client, served, step["attributes"])  # built, not sent: are the values fit?
    except ValueError as exc:
        return str(exc)
    return None


async def _send(session, run: dict, step: dict, by: dict) -> Optional[str]:
    """Send ``step`` to the run's node and set its detail and result; None once done, else why not."""
    from scanner_registers import RegisterNotApplied  # imports the compiled DSDL, ready once connected
    scanner, node_id = session.scanner, run["node_id"]
    if step["do"] == "write":
        try:
            held = await write_register_noted(session, node_id, step["register"], step["value"], step["type"], by)
        except TimeoutError:
            return "No answer: the node may or may not have taken the value"
        except (RegisterNotApplied, ValueError) as exc:
            return str(exc)
        step.update(detail=f"holds {_said(held, step['type'])}", result=held)
    elif step["do"] == "read":
        entry = await scanner.read_register(node_id, step["register"])
        if entry is None:
            return "No answer"
        if entry["type"] == "empty":
            return f"Node {node_id} has no register '{step['register']}'"
        holds = f"holds {_said(entry['value'], entry['type'])}"
        try:
            if "expect" in step and not scanner._holds(entry["type"], step["expect"], entry["held"]):
                return f"{holds}, not {_said(step['expect'], entry['type'])}"
        except ValueError as exc:
            return str(exc)
        step.update(detail=holds, result=entry["value"])
    elif step["do"] == "call":
        try:
            answer, latency_ms = await call_service_noted(session, node_id, step["service_id"], step["type"],
                                                          step["attributes"], by)
        except asyncio.TimeoutError:
            return "No answer"
        except (ValueError, ConnectionError) as exc:
            return str(exc)
        response = json.loads(answer)
        got = {key: response.get(key) if isinstance(response, dict) else None for key in step["expect"]}
        if got != step["expect"]:
            return f"answered {_fields(got)}, not {_fields(step['expect'])}"
        step.update(detail=f"answered {_fields(got)}" if got else f"answered in {latency_ms} ms", result=response)
    else:
        return await _restart(session, run, step, by)
    return None


def _said(value: str, reg_type: str) -> str:
    """A register's value as a step's detail gives it: a string in quotes, so that an empty one shows."""
    return json.dumps(value) if reg_type == "string" else value


def _fields(fields: dict) -> str:
    """An answer's fields as a step's detail gives them, such as: status 0."""
    return ", ".join(f"{key} {json.dumps(value)}" for key, value in fields.items())


async def _restart(session, run: dict, step: dict, by: dict) -> Optional[str]:
    """Restart the node and wait until it is back, its registers read again; then the run goes on with
    it on the node-ID it is on now, which it may have changed. None once it is back, else why not."""
    scanner, node_id = session.scanner, run["node_id"]
    settled_by = time.monotonic() + SETTLE_TIMEOUT_S
    while (scanner._prev_uptime.get(node_id) or 0) < UPTIME_SLACK_S and time.monotonic() < settled_by:
        await asyncio.sleep(0.1)  # restarted so soon after its start, its uptime would not show it
    uptime_before, seen_before = scanner._prev_uptime.get(node_id), scanner.all_nodes[node_id]._last_seen_mono
    meta = scanner.service_metadata.get((node_id, EXECUTE_COMMAND_ID)) or {}
    started = time.monotonic()
    try:
        answer, _ = await call_service_noted(session, node_id, EXECUTE_COMMAND_ID,
                                             f"{meta.get('namespace')}.{meta.get('service_name')}",
                                             {"command": {"value": COMMAND_RESTART}}, by)
    except (asyncio.TimeoutError, ConnectionError):
        pass  # a node may restart before it answers
    except ValueError as exc:
        return str(exc)
    else:
        status = json.loads(answer).get("status")
        if status != 0:
            return f"Node {node_id} did not restart: it answered status {status}"
    while time.monotonic() - started < RESTART_TIMEOUT_S:
        back = _back_from_restart(session, run["unique_id"], node_id, uptime_before, seen_before)
        if back is not None:
            run["node_id"] = back
            moved = f", on node {back}" if back != node_id else ""
            step.update(detail=f"back after {time.monotonic() - started:.1f} s{moved}", result=back)
            return None
        await asyncio.sleep(0.1)
    return f"Node {node_id} was not back, its registers read, within {RESTART_TIMEOUT_S:.0f} s"


def _back_from_restart(session, unique_id: Optional[str], node_id: int, uptime_before: Optional[int],
                       seen_before: float) -> Optional[int]:
    """The node-ID the device restarted on ``node_id`` is on once it is back, registered again; None until
    then. It has restarted when it is on another node-ID now (followed by its unique-ID), or when a
    heartbeat gives a lower uptime than ``uptime_before``, or one it could not have had counting on from
    it since ``seen_before``: a node restarted within seconds of its start may not show a lower one."""
    scanner = session.scanner
    now_id = scanner.identity_map.get_nid(unique_id) if unique_id else None
    if now_id is None:  # not "or": a device can be on node-ID 0
        now_id = node_id
    node = scanner.all_nodes.get(now_id)
    if node is None or not node.has_appeared or node.has_disappeared or not node.registered \
            or now_id not in session.registered_nodes:
        return None
    if now_id != node_id:
        return now_id
    uptime = scanner._prev_uptime.get(now_id)
    if uptime is None or uptime_before is None or node._last_seen_mono <= seen_before:
        return None
    counted_on = uptime_before + (node._last_seen_mono - seen_before)
    return now_id if uptime < uptime_before or uptime + UPTIME_SLACK_S < counted_on else None

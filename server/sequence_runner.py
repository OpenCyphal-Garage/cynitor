"""Runs a sequence (sequences.py) on a node, its steps in a row, one run at a time.

First every step is looked up on the node, which changes nothing there. A step that names a register, a service or
a port the node has none of is skipped, unless it is ``required``, so that one sequence serves nodes that differ.
Anything else in the way ends the run with nothing sent: a read-only register, one of another type, a value that
does not fit, a service of another type, a request field it has none of; and so does a node that has nothing of what
the steps name. Then the steps go one at a time; the first that fails ends the run, and those after it do not run.
Nothing is undone. Each write and call is noted in the node's history as the API's are, with the sequence's name.

The run is kept in memory, with each step's outcome. stop() ends it, and so does a disconnect.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from api_helpers import MAX_SUBJECT_ID
from api_nodes import call_service_noted, write_register_noted
from sequences import DEFAULT_TIMEOUTS_S, NUMBER_TYPES

logger = logging.getLogger(__name__)

EXECUTE_COMMAND_ID = 435        # uavcan.node.ExecuteCommand's fixed service-ID
COMMAND_RESTART = 65535         # its COMMAND_RESTART
PORT_LIST_SUBJECT_ID = 7510     # uavcan.node.port.List's fixed subject-ID
# A heartbeat's uptime is in whole seconds, by the node's own clock: how far it may fall short of the
# time that passed between two heartbeats, the node not having restarted.
UPTIME_SLACK_S = 2.0
SETTLE_TIMEOUT_S = 4.0          # for a node to have run that long before it is restarted; some do not count
RETRY_S = 0.5                   # between two tries of a check that has time to come true
LISTEN_S = 0.05                 # between two looks at the messages that came
QUIET_S = 2.0                   # a publisher silent for this long, and for three of its periods, has stopped


class NotOnNode(ValueError):
    """The node has no such register, service or port: the step that names it is skipped, unless it is required."""


@dataclass
class _Context:
    """What a run's steps work with. A step that fails raises ValueError, saying why."""

    session: Any
    run: dict                   # the run, as the API gives it
    register_names: Optional[set[str]] = None  # the node's, once a read was not answered (_register)
    changed_unix: float = 0.0   # the node as it is now dates from here: its last write, call or start

    @property
    def scanner(self) -> Any:
        return self.session.scanner

    @property
    def node_id(self) -> int:   # which a restart can change
        return self.run["node_id"]

    @property
    def by(self) -> dict:       # for the node's history
        return {"client": self.run["client"], "sequence": self.run["name"]}


class SequenceRunner:
    """Runs a sequence on a node in the background, one at a time. ``run`` is the latest run, kept until
    the next starts: its ``state`` is checking, running, done, failed or stopped, and each step has a
    ``status`` (pending, running, ok, failed, skipped as the node has none of what it names, stopped, or
    not_run as the run ended before it), a ``detail`` and a ``result``."""

    def __init__(self) -> None:
        self.run: Optional[dict] = None
        self._task: Optional[asyncio.Task] = None
        self._stop_reason = "Stopped"

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def view(self) -> Optional[dict]:
        return copy.deepcopy(self.run)

    async def check(self, session, node_id: int, sequence: dict, unique_id: Optional[str] = None) -> dict:
        """Look ``sequence`` up on ``node_id`` as a run does first, and send nothing else: ``{node_id, unique_id,
        error, steps}``, each step ``pending``, ``skipped`` or ``failed``, and ``error`` why it could not run.
        Raises what start() does."""
        run = self._new_run(session, node_id, sequence, None, unique_id)
        error = await _look_up(_Context(session, run))
        return {"node_id": node_id, "unique_id": run["unique_id"], "error": error, "steps": run["steps"]}

    def start(self, session, node_id: int, sequence: dict, client: Optional[str],
              unique_id: Optional[str] = None) -> dict:
        """Start ``sequence`` (normalize_definition's) on ``node_id`` and give the run. RuntimeError while
        another runs, or the node is offline, its registers not read yet, or another device than the one
        ``unique_id`` names; LookupError for a node never seen."""
        self.run = self._new_run(session, node_id, sequence, client, unique_id)
        self._stop_reason = "Stopped"
        self._task = asyncio.get_running_loop().create_task(self._run(_Context(session, self.run)))
        logger.info("Sequence %r runs on node %d", sequence["name"], node_id)
        return copy.deepcopy(self.run)

    def _new_run(self, session, node_id: int, sequence: dict, client: Optional[str],
                 unique_id: Optional[str]) -> dict:
        """The run of ``sequence`` on ``node_id``, nothing done yet; raises what start() does."""
        if self.running and self.run is not None:
            raise RuntimeError(f"{self.run['name']!r} runs on node {self.run['node_id']}: stop it first")
        node = session.scanner.all_nodes.get(node_id)
        if node is None or not node.has_appeared:
            raise LookupError(f"No node {node_id} has been seen on the bus")
        if node.has_disappeared:
            raise RuntimeError(f"Node {node_id} is offline")
        if not node.registered or node_id not in session.registered_nodes:
            raise RuntimeError(f"Node {node_id}'s registers are not read yet: try again in a moment")
        device = session.scanner._get_node_unique_id_hex(node_id)
        if unique_id is not None and unique_id.lower() != device:
            raise RuntimeError(f"Node {node_id} is another device now (unique-ID {device}): nothing was sent")
        return {
            "name": sequence["name"], "node_id": node_id, "unique_id": device, "client": client,
            "state": "checking", "error": None, "started_unix": time.time(), "ended_unix": None,
            "steps": [{**step, "status": "pending", "detail": None, "result": None} for step in sequence["steps"]],
        }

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

    async def _run(self, context: _Context) -> None:
        run, steps = context.run, context.run["steps"]
        try:
            if problem := await _look_up(context):
                self._end(run, "failed", problem)
                return
            run["state"] = "running"
            for number, step in enumerate(steps, 1):
                if step["status"] == "skipped":
                    continue
                step["status"] = "running"
                try:
                    detail, result = await _DO[step["do"]](context, step)
                except ValueError as exc:
                    step.update(status="failed", detail=str(exc))
                    self._end(run, "failed", f"Step {number}: {exc}")
                    return
                step.update(status="ok", detail=detail, result=result)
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
                step["status"] = "not_run"
        run.update(state=state, error=error, ended_unix=time.time())
        logger.info("Sequence %r on node %d: %s%s", run["name"], run["node_id"], state, f" ({error})" if error else "")


# ── Looking the steps up, before anything is sent ──

async def _look_up(context: _Context) -> Optional[str]:
    """Look every step up on the node, sending it nothing but register reads, and mark those it has nothing for as
    skipped. Why the run cannot go on, or None."""
    steps = context.run["steps"]
    for number, step in enumerate(steps, 1):
        try:
            await _check(context, step)
        except ValueError as exc:
            if isinstance(exc, NotOnNode) and not step.get("required"):
                step.update(status="skipped", detail=str(exc))
                continue
            step.update(status="failed", detail=str(exc))
            return f"Step {number}: {exc}. Nothing was sent"
    # A wait and a restart go with every node: on their own, beside steps that do not, they are not what was meant.
    if any(step["status"] == "skipped" for step in steps) \
            and all(step["status"] == "skipped" or step["do"] in ("wait", "restart") for step in steps):
        return f"Node {context.node_id} has none of what the steps name. Nothing was sent"
    return None


async def _check(context: _Context, step: dict) -> None:
    """NotOnNode if the node has none of what ``step`` names, ValueError if the step could not be sent to it."""
    kind = step["do"]
    if kind in ("write", "read"):
        name, scanner = step["register"], context.scanner
        entry = await _register(context, name)
        if kind == "write":
            scanner.check_register_write(context.node_id, name, entry["type"], entry["access"] == "read-write",
                                         step["type"], step["value"])
            return
        if "type" in step:
            scanner._check_register_type(step["type"], entry["type"])
        if "expect" in step:
            scanner._register_value(entry["type"], step["expect"])  # a value the register can hold
        if ("min" in step or "max" in step) and entry["type"] not in NUMBER_TYPES:
            raise ValueError(f"Register '{name}' is of type {entry['type']}: min and max are for numbers")
    elif "port" in step:
        await _register(context, _port_register(step))
    elif kind in ("call", "restart"):
        _check_service(context, step)


def _check_service(context: _Context, step: dict) -> None:
    scanner, node_id = context.scanner, context.node_id
    service_id = step.get("service_id", EXECUTE_COMMAND_ID)  # a restart is a command
    if service_id not in scanner.all_nodes[node_id].server_ServiceIDs:
        raise NotOnNode(f"Node {node_id} serves no " + (
            "uavcan.node.ExecuteCommand: it cannot be restarted" if step["do"] == "restart" else f"service {service_id}"))
    meta, client = (known.get((node_id, service_id)) for known in (scanner.service_metadata, scanner.service_clients))
    if not meta or meta.get("unavailable") or client is None:
        raise ValueError(f"Service {service_id} of node {node_id} cannot be called: Cynitor does not know its type")
    if step["do"] == "restart":
        return
    served = f"{meta['namespace']}.{meta['service_name']}"
    if served != step["type"]:
        raise ValueError(f"Service {service_id} of node {node_id} is {served}, not {step['type']}")
    # A field the request has none of would be left out, and the request sent all the same.
    unknown = set(step["attributes"]) - {attribute.name for attribute in client.dtype.Request._MODEL_.attributes}
    if unknown:
        raise ValueError(f"{served} has no request field {', '.join(sorted(unknown))}")
    scanner._build_request(client, served, step["attributes"])  # built, not sent: are the values fit?


async def _register(context: _Context, name: str) -> dict:
    """The register as the node holds it now (read_register's); NotOnNode if it has none of that name."""
    absent = context.register_names is not None and name not in context.register_names
    entry = None if absent else await context.scanner.read_register(context.node_id, name)
    if entry is None and context.register_names is None:
        # Some firmware does not answer for a name it does not have: its list of names tells.
        context.register_names = await context.scanner.register_names(context.node_id)
        absent = context.register_names is not None and name not in context.register_names
    if entry is None and not absent:
        raise ValueError(f"Node {context.node_id} did not answer a read of register '{name}'")
    if entry is None or entry["type"] == "empty":  # the latter is Cyphal's answer for a name it does not have
        raise NotOnNode(f"Node {context.node_id} has no register '{name}'")
    return entry


# ── The steps: each gives its detail and its result ──

async def _write(context: _Context, step: dict) -> tuple[str, Any]:
    from scanner_registers import RegisterNotApplied  # imports the compiled DSDL, ready once connected
    try:
        held = await write_register_noted(context.session, context.node_id, step["register"], step["value"],
                                          step["type"], context.by)
    except TimeoutError:
        raise ValueError("No answer: the node may or may not have taken the value") from None
    except RegisterNotApplied as exc:
        raise ValueError(str(exc)) from None
    finally:
        context.changed_unix = time.time()
    return f"holds {_as_typed(held, step['type'])}", held


async def _read(context: _Context, step: dict) -> tuple[str, Any]:
    async def attempt():
        entry = await _register(context, step["register"])
        holds = f"holds {_as_typed(entry['value'], entry['type'])}"
        if "expect" in step and not context.scanner._holds(entry["type"], step["expect"], entry["held"]):
            raise ValueError(f"{holds}, not {_as_typed(step['expect'], entry['type'])}")
        if not _in_range(entry["held"], step.get("min"), step.get("max")):
            raise ValueError(f"{holds}, not {_range(step.get('min'), step.get('max'))}")
        return holds, entry["value"]
    return await _in_time(step, attempt)


async def _call(context: _Context, step: dict) -> tuple[str, Any]:
    timeout_s = _timeout(step)
    try:
        answer, latency_ms = await call_service_noted(context.session, context.node_id, step["service_id"],
                                                      step["type"], step["attributes"], context.by, timeout_s)
    except asyncio.TimeoutError:
        raise ValueError(f"No answer in {timeout_s:g} s") from None
    except ConnectionError as exc:
        raise ValueError(str(exc)) from None
    finally:
        context.changed_unix = time.time()
    response = json.loads(answer, parse_constant=lambda _: None)  # NaN and infinity, which JSON has no word for
    got = {key: response.get(key) if isinstance(response, dict) else None for key in step["expect"]}
    if not all(_same(got[key], expected) for key, expected in step["expect"].items()):
        raise ValueError(f"answered {_fields(got)}, not {_fields(step['expect'])}")
    return f"answered {_fields(got)}" if got else f"answered in {latency_ms} ms", response


async def _wait(_context: _Context, step: dict) -> tuple[str, Any]:
    await asyncio.sleep(step["seconds"])
    return f"waited {step['seconds']:g} s", None


async def _restart(context: _Context, step: dict) -> tuple[str, Any]:
    """Restart the node and wait until it is back, its registers read again; then the run goes on with
    it on the node-ID it is on now, which it may have changed."""
    session, scanner, node_id = context.session, context.scanner, context.node_id
    settled_by = time.monotonic() + SETTLE_TIMEOUT_S
    while (scanner._prev_uptime.get(node_id) or 0) < UPTIME_SLACK_S and time.monotonic() < settled_by:
        await asyncio.sleep(0.1)  # restarted so soon after its start, its uptime would not show it
    uptime_before, seen_before = scanner._prev_uptime.get(node_id), scanner.all_nodes[node_id]._last_seen_mono
    meta = scanner.service_metadata.get((node_id, EXECUTE_COMMAND_ID)) or {}
    timeout_s, started, sent_unix = _timeout(step), time.monotonic(), time.time()
    try:
        answer, _ = await call_service_noted(session, node_id, EXECUTE_COMMAND_ID,
                                             f"{meta.get('namespace')}.{meta.get('service_name')}",
                                             {"command": {"value": COMMAND_RESTART}}, context.by,
                                             min(timeout_s, DEFAULT_TIMEOUTS_S["call"]))
    except (asyncio.TimeoutError, ConnectionError):
        pass  # a node may restart before it answers
    else:
        status = json.loads(answer).get("status")
        if status != 0:
            raise ValueError(f"Node {node_id} did not restart: it answered status {status}")
    reread = False
    while time.monotonic() - started < timeout_s:
        reread = reread or node_id not in session.registered_nodes  # gone for long enough to be registered anew
        back = _back_from_restart(session, context.run["unique_id"], node_id, uptime_before, seen_before)
        # Back before it was missed, the node is still registered as it was: its ports may have changed with the
        # restart, so main.register_nodes is to read its registers again.
        if back == node_id and not reread:
            reread, scanner.all_nodes[node_id].registered = True, False
        elif back is not None:
            context.run["node_id"] = back
            context.register_names = None  # other firmware may run now
            # What it has said since it started counts, not what it said after the command and before.
            context.changed_unix = max(sent_unix, time.time() - (scanner._prev_uptime.get(back) or 0) - 1.0)
            moved = f", on node {back}" if back != node_id else ""
            return f"back after {time.monotonic() - started:.1f} s{moved}", back
        await asyncio.sleep(0.1)
    raise ValueError(f"Node {node_id} was not back, its registers read, within {timeout_s:g} s")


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


async def _publishes(context: _Context, step: dict) -> tuple[str, Any]:
    """Listen to what the node publishes on the subject from now on, until a message has what the step expects of
    its field; to check the rate, for as long as the step has."""
    subject_id, timeout_s = await _subject_id(context, step), _timeout(step)
    if subject_id not in context.scanner.subject_types and subject_id not in context.scanner.ALWAYS_DECODED:
        raise ValueError(f"Cynitor does not know the type of subject {subject_id}: set it in the Subjects view")
    field, rated = step.get("field"), "min_hz" in step or "max_hz" in step
    times: list[float] = []      # when each message came
    value, problem = None, None  # the field's value, and what is wrong with it
    session = context.session
    queue = session.telemetry.subscribe(max_queue=5000, label="sequence")
    session.on_demand.set_watched(queue, {subject_id})  # so that it is decoded, if only what is watched is
    started, started_unix = time.monotonic(), time.time()
    try:
        while time.monotonic() - started < timeout_s and (rated or problem or not times):
            await asyncio.sleep(LISTEN_S)
            while not queue.empty():
                event = queue.get_nowait()
                if not event or event["subject_id"] != subject_id or event["publisher_node_id"] != context.node_id \
                        or event.get("undecoded") or event["timestamp_unix"] < started_unix:
                    continue
                times.append(event["timestamp_unix"])
                if field and (problem or value is None):
                    value, problem = _field_value(event["attributes"], step)
    finally:
        session.on_demand.set_watched(queue, None)
        session.telemetry.unsubscribe(queue)
    if not times:
        raise ValueError(f"Node {context.node_id} published nothing on subject {subject_id} in {timeout_s:g} s")
    if problem:
        raise ValueError(f"{problem}, on subject {subject_id} in {timeout_s:g} s")
    said: list[str] = []
    result: dict[str, Any] = {"subject_id": subject_id}
    if field:
        said.append(f"{field} {_shown(value)}")
        result["value"] = value
    if rated:
        result["rate_hz"] = _checked_rate(times, step)
        said.append(f"{result['rate_hz']:g} Hz")
    return f"subject {subject_id}: {', '.join(said) or f'heard after {time.monotonic() - started:.1f} s'}", result


def _field_value(attributes: list[dict], step: dict) -> tuple[Any, Optional[str]]:
    """The value of the step's field in a message (an event's attributes), and what is wrong with it, if anything.
    ``velocity[0]`` is the first of a list, as the plots name it."""
    values = {attribute["attribute"]: attribute["value"] for attribute in attributes}
    field, value = step["field"], values.get(step["field"])
    if field not in values:
        element = re.fullmatch(r"(.+)\[(\d+)\]", field)
        whole = values.get(element[1]) if element else None
        if element is None or not isinstance(whole, list) or int(element[2]) >= len(whole):
            return None, f"No field {field} in the messages, which have {', '.join(values) or 'none'}"
        value = whole[int(element[2])]
    if "expect" in step:
        fits, wanted = _same(value, step["expect"]), _shown(step["expect"])
    else:
        fits, wanted = _in_range(value, step.get("min"), step.get("max")), _range(step.get("min"), step.get("max"))
    return value, None if fits else f"{field} {_shown(value)}, not {wanted}"


def _checked_rate(times: list[float], step: dict) -> float:
    """The messages a second of a publisher whose messages came at ``times``; ValueError if it is not the step's."""
    if len(times) < 2:
        raise ValueError("Only one message came: too few to tell the rate")
    rate = (len(times) - 1) / max(times[-1] - times[0], 1e-6)
    if time.time() - times[-1] > max(QUIET_S, 3 / rate):
        raise ValueError(f"The messages stopped after {times[-1] - times[0]:.1f} s")
    if not _in_range(rate, step.get("min_hz"), step.get("max_hz")):
        raise ValueError(f"{round(rate, 2):g} Hz, not {_range(step.get('min_hz'), step.get('max_hz'))} Hz")
    return round(rate, 2)


async def _subscribes(context: _Context, step: dict) -> tuple[str, Any]:
    """Whether the node lists the subject among those it subscribes to, in a port list (uavcan.node.port.List) it
    sent since it was last changed: that is what it says, not that it does something with the messages."""
    async def attempt():
        subject_id, node_id = await _subject_id(context, step), context.node_id
        node = context.scanner.all_nodes[node_id]
        latest = context.session.telemetry.latest_by_node.get(node_id, {}).get(PORT_LIST_SUBJECT_ID)
        if not node.has_published_port_list or latest is None or latest["timestamp_unix"] < context.changed_unix:
            raise ValueError(f"Node {node_id} has not listed its ports")
        if node.port_list.subscribers.total is None and subject_id not in {
                int(getattr(subject, "value", subject)) for subject in node.subscriber_SubjectIDs}:
            raise ValueError(f"Node {node_id} does not list subject {subject_id} among its subscriptions")
        return f"lists subject {subject_id}", subject_id
    return await _in_time(step, attempt)


_DO: dict[str, Callable[[_Context, dict], Awaitable[tuple[str, Any]]]] = {
    "write": _write, "read": _read, "call": _call, "restart": _restart, "wait": _wait,
    "publishes": _publishes, "subscribes": _subscribes,
}


# ── What the steps share ──

def _timeout(step: dict) -> float:
    return step.get("timeout_s", DEFAULT_TIMEOUTS_S[step["do"]])


async def _in_time(step: dict, attempt: Callable[[], Awaitable[tuple[str, Any]]]) -> tuple[str, Any]:
    """What ``attempt`` gives, tried again while it raises ValueError until the step's time is up."""
    timeout_s = _timeout(step)
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            return await attempt()
        except ValueError as exc:
            if time.monotonic() + RETRY_S >= deadline:
                raise ValueError(f"{exc}, after {timeout_s:g} s" if timeout_s else str(exc)) from None
        await asyncio.sleep(RETRY_S)


def _port_register(step: dict) -> str:
    """The register that holds the subject-ID of the step's port."""
    return f"uavcan.{'pub' if step['do'] == 'publishes' else 'sub'}.{step['port']}.id"


async def _subject_id(context: _Context, step: dict) -> int:
    """The subject the step is about: by its number, or the one its port has on this node now."""
    if "subject_id" in step:
        return step["subject_id"]
    entry = await _register(context, _port_register(step))
    held = entry["held"]
    if not isinstance(held, int) or isinstance(held, bool) or not 0 <= held <= MAX_SUBJECT_ID:
        raise ValueError(f"Port {step['port']} is not in use: '{_port_register(step)}' holds {entry['value']}")
    return held


def _in_range(value: Any, low: Optional[float], high: Optional[float]) -> bool:
    """Whether ``value``, or each element of a list, is from ``low`` to ``high``, where given. A limit itself is
    in the range as a real32 holds it, too: 0.1 is 0.100000001 there."""
    if low is None and high is None:
        return True
    values = value if isinstance(value, list) else [value]
    return bool(values) and all(
        isinstance(v, (int, float))
        and (low is None or v >= low or math.isclose(v, low, rel_tol=1e-6))
        and (high is None or v <= high or math.isclose(v, high, rel_tol=1e-6)) for v in values)


def _same(value: Any, expected: Any) -> bool:
    """Whether a field holds ``expected``: a float as near as a real32 can hold it, text also where a number is
    expected that reads the same."""
    if isinstance(value, list) and isinstance(expected, list):
        return len(value) == len(expected) and all(map(_same, value, expected))
    if isinstance(value, float) and isinstance(expected, (int, float)):
        return math.isclose(value, expected, rel_tol=1e-6)
    return value == expected or (isinstance(value, str) and value == str(expected))


def _range(low: Optional[float], high: Optional[float]) -> str:
    """A range as a step's detail gives it: 9 to 11, 9 or more, 11 or less."""
    if low is None:
        return f"{_shown(high)} or less"
    return f"{_shown(low)} or more" if high is None else f"{_shown(low)} to {_shown(high)}"


def _shown(value: Any) -> str:
    """A field's value as a step's detail gives it, a float in the digits a real32 has."""
    if isinstance(value, list):
        return f"[{', '.join(map(_shown, value))}]"
    return f"{value:.7g}" if isinstance(value, float) else json.dumps(value)


def _as_typed(value: str, reg_type: str) -> str:
    """A register's value as a step's detail gives it: a string in quotes, so that an empty one shows."""
    return json.dumps(value) if reg_type == "string" else value


def _fields(fields: dict) -> str:
    """An answer's fields as a step's detail gives them, such as: status 0."""
    return ", ".join(f"{key} {json.dumps(value)}" for key, value in fields.items())

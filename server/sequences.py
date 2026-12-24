"""Sequences: steps saved to run on a node in a row, so that setting a node up (commissioning it) is the same each
time, not clicked through by hand, and ends in a check that it works.

A step writes or checks a register, calls a service, restarts the node, waits, or checks what the node publishes or
subscribes to. This module says what a sequence may hold (normalize_definition) and keeps them in the data folder,
in sequences.json (SequenceStore); sequence_runner.py runs one, and api_sequences.py is their API.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import sys
from pathlib import Path
from typing import Any, Optional

from api_helpers import MAX_SERVICE_ID, MAX_SUBJECT_ID

logger = logging.getLogger(__name__)

MAX_SEQUENCES = 50
MAX_STEPS = 100
MAX_NAME_CHARS = 64
MAX_REGISTER_NAME_BYTES = 255   # uavcan.register.Name
MAX_PORT_NAME_BYTES = 200       # with "uavcan.pub." before it and ".type" after it, still a register's name
MAX_TIMEOUT_S = 600.0           # of a step, and the longest wait

# How long a step may take that says nothing of it: a read is tried once, a restarted node has its registers read
# again, and a node lists its ports every 10 s at least (uavcan.node.port.List).
DEFAULT_TIMEOUTS_S = {"read": 0.0, "call": 5.0, "restart": 30.0, "publishes": 5.0, "subscribes": 15.0}

NUMBER_TYPES = frozenset({
    "bit", "integer64", "integer32", "integer16", "integer8",
    "natural64", "natural32", "natural16", "natural8", "real64", "real32", "real16"})
REGISTER_TYPES = NUMBER_TYPES | {"string", "unstructured"}

# Each kind of step: the fields it needs, and those it may have, besides "do".
_STEP_FIELDS: dict[str, tuple[set[str], set[str]]] = {
    "write": ({"register", "type", "value"}, {"required"}),
    "read": ({"register"}, {"type", "expect", "min", "max", "timeout_s", "required"}),
    "call": ({"service_id", "type"}, {"attributes", "expect", "timeout_s", "required"}),
    "restart": (set(), {"timeout_s", "required"}),
    "wait": ({"seconds"}, set()),
    "publishes": (set(), {"subject_id", "port", "field", "expect", "min", "max", "min_hz", "max_hz",
                          "timeout_s", "required"}),
    "subscribes": (set(), {"subject_id", "port", "timeout_s", "required"}),
}
# The kinds that change nothing on the node: a session that takes no commands runs them.
READ_ONLY_STEPS = frozenset({"read", "wait", "publishes", "subscribes"})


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
    if not isinstance(steps, list) or len(steps) > MAX_STEPS:
        raise ValueError(f"steps: a list of up to {MAX_STEPS}")
    definition = {"name": name.strip(),
                  "steps": [_normalize_step(step, f"steps[{i}]") for i, step in enumerate(steps)]}
    try:
        json.dumps(definition, allow_nan=False)
    except ValueError:  # in a call's request, say: Python reads NaN, a browser given it reads none of the list
        raise ValueError("steps: NaN and infinity are not JSON") from None
    return definition


def _normalize_step(raw: Any, path: str) -> dict:
    do = raw.get("do") if isinstance(raw, dict) else None
    if not isinstance(do, str) or do not in _STEP_FIELDS:
        raise ValueError(f"{path}.do: {', '.join(list(_STEP_FIELDS)[:-1])} or {list(_STEP_FIELDS)[-1]}")
    needed, optional = _STEP_FIELDS[do]
    fields = set(raw) - {"do"}
    if missing := needed - fields:
        raise ValueError(f"{path}: a {do} step needs {', '.join(sorted(missing))}")
    if unknown := fields - needed - optional:
        raise ValueError(f"{path}: a {do} step has no {', '.join(sorted(unknown))}")
    step: dict[str, Any] = {"do": do}
    if do in ("write", "read"):
        step.update(_register_fields(raw, path))
    elif do == "call":
        step.update(_call_fields(raw, path))
    elif do in ("publishes", "subscribes"):
        step.update(_subject_fields(raw, path))
    elif do == "wait":
        step["seconds"] = _number(raw["seconds"], f"{path}.seconds", 0, MAX_TIMEOUT_S)
    if "timeout_s" in raw:
        step["timeout_s"] = _number(raw["timeout_s"], f"{path}.timeout_s", 0 if do == "read" else 0.1, MAX_TIMEOUT_S)
    if not isinstance(raw.get("required", False), bool):
        raise ValueError(f"{path}.required: true or false")
    if raw.get("required"):
        step["required"] = True
    return step


def _register_fields(raw: dict, path: str) -> dict:
    """What a write or a read says of its register."""
    name = raw["register"]
    if not isinstance(name, str) or not name or len(name.encode("utf-8")) > MAX_REGISTER_NAME_BYTES:
        raise ValueError(f"{path}.register: a register's name, 1 to {MAX_REGISTER_NAME_BYTES} bytes")
    step = {"register": name}
    if "type" in raw:
        if not isinstance(raw["type"], str) or raw["type"] not in REGISTER_TYPES:
            raise ValueError(f"{path}.type: a register type, such as natural16, real32 or string")
        step["type"] = raw["type"]
    for key in ("value", "expect"):
        if key in raw:
            step[key] = _text(raw[key], f"{path}.{key}")
    return {**step, **_expected_range(raw, path)}


def _call_fields(raw: dict, path: str) -> dict:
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
    return {"service_id": service_id, "type": service_type, "attributes": attributes, "expect": expect}


def _subject_fields(raw: dict, path: str) -> dict:
    """What a publishes or a subscribes step says of its subject, and of the messages on it."""
    if ("subject_id" in raw) == ("port" in raw):
        raise ValueError(f"{path}: a {raw['do']} step needs subject_id, or port: the subject's name in the "
                         "node's registers")
    step: dict[str, Any] = {}
    if "port" in raw:
        port = raw["port"]
        if not isinstance(port, str) or not port or len(port.encode("utf-8")) > MAX_PORT_NAME_BYTES:
            raise ValueError(f"{path}.port: the name in uavcan.pub.<name>.id or uavcan.sub.<name>.id")
        step["port"] = port
    else:
        subject_id = raw["subject_id"]
        if not isinstance(subject_id, int) or isinstance(subject_id, bool) or not 0 <= subject_id <= MAX_SUBJECT_ID:
            raise ValueError(f"{path}.subject_id: 0 to {MAX_SUBJECT_ID}")
        step["subject_id"] = subject_id
    if ("field" in raw) != bool({"expect", "min", "max"} & set(raw)):
        raise ValueError(f"{path}: field goes with what it must be: expect, or min and max")
    if "field" in raw:
        if not isinstance(raw["field"], str) or not raw["field"].strip():
            raise ValueError(f"{path}.field: a message field, such as value or velocity.x")
        step["field"] = raw["field"].strip()
    if "expect" in raw:
        if raw["expect"] is None or isinstance(raw["expect"], dict):
            raise ValueError(f"{path}.expect: a number, text, true or false, or a list of them")
        step["expect"] = raw["expect"]
    return {**step, **_expected_range(raw, path), **_limits(raw, path, "min_hz", "max_hz", at_least=0)}


def _expected_range(raw: dict, path: str) -> dict:
    """``raw``'s min and max, the range a value must be in, which goes without ``expect``."""
    limits = _limits(raw, path, "min", "max")
    if limits and "expect" in raw:
        raise ValueError(f"{path}: expect, or min and max, not both")
    return limits


def _limits(raw: dict, path: str, low: str, high: str, at_least: Optional[float] = None) -> dict:
    """The numbers ``raw`` has as ``low`` and ``high``, one of them or both."""
    limits = {key: _number(raw[key], f"{path}.{key}", at_least) for key in (low, high) if key in raw}
    if len(limits) == 2 and limits[low] > limits[high]:
        raise ValueError(f"{path}.{low}: more than {high}")
    return limits


def _number(value: Any, path: str, low: Optional[float] = None, high: Optional[float] = None):
    """``value`` if it is a number, from ``low`` to ``high`` where given; never NaN or infinity, which JSON lacks."""
    largest = sys.float_info.max
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not (-largest if low is None else low) <= value <= (largest if high is None else high):
        allowed = "" if low is None else f", {low:g} or more" if high is None else f", {low:g} to {high:g}"
        raise ValueError(f"{path}: a number{allowed}")
    return value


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

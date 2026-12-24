"""Sequences: steps saved to run on a node in a row (see sequences.py).

Handlers of the REST API, which WebSocketServer (websocket_server.py) inherits and routes to."""

from typing import Optional

from aiohttp import web

from api_helpers import MAX_NODE_ID, ApiHandlers, command_refusal, listen_only_refusal
from sequences import (DEFAULT_TIMEOUTS_S, MAX_SEQUENCES, MAX_STEPS, MAX_TIMEOUT_S, READ_ONLY_STEPS, UnknownSequence,
                       normalize_definition)


class SequencesApi(ApiHandlers):
    """The sequences part of WebSocketServer, which has the session and the rest these use."""

    _LIMITS = {"sequences": MAX_SEQUENCES, "steps": MAX_STEPS, "timeout_s": MAX_TIMEOUT_S,
               "default_timeouts_s": DEFAULT_TIMEOUTS_S}

    async def _get_sequences(self, request: web.Request) -> web.Response:
        return web.json_response({"sequences": self.session.sequences.list(),
                                  "run": self.session.sequence_runner.view(), "limits": self._LIMITS})

    async def _add_sequence(self, request: web.Request) -> web.Response:
        definition, err = await self._read_sequence(request)
        if err:
            return err
        try:
            return web.json_response(self.session.sequences.add(definition), status=201)
        except RuntimeError as e:
            return web.json_response({"error": str(e)}, status=409)

    async def _replace_sequence(self, request: web.Request) -> web.Response:
        definition, err = await self._read_sequence(request)
        if err:
            return err
        try:
            return web.json_response(self.session.sequences.replace(request.match_info["seq_id"], definition))
        except UnknownSequence as e:
            return web.json_response({"error": str(e)}, status=404)

    async def _delete_sequence(self, request: web.Request) -> web.Response:
        seq_id = request.match_info["seq_id"]
        try:
            self.session.sequences.delete(seq_id)
        except UnknownSequence as e:
            return web.json_response({"error": str(e)}, status=404)
        return web.json_response({"deleted": seq_id})

    async def _run_sequence(self, request: web.Request) -> web.Response:
        """Run the steps the request carries, so that what was confirmed is what runs."""
        node_id, unique_id, sequence, err = await self._read_run(request)
        if err:
            return err
        try:
            run = self.session.sequence_runner.start(self.session, node_id, sequence, request.remote, unique_id)
        except (LookupError, RuntimeError) as e:
            return self._not_run(e)
        return web.json_response(run, status=202)

    async def _check_sequence(self, request: web.Request) -> web.Response:
        """What a run of the same request would do with each step, looked up on the node; nothing is changed there."""
        node_id, unique_id, sequence, err = await self._read_run(request)
        if err:
            return err
        try:
            return web.json_response(
                await self.session.sequence_runner.check(self.session, node_id, sequence, unique_id))
        except (LookupError, RuntimeError) as e:
            return self._not_run(e)

    @staticmethod
    def _not_run(error: Exception) -> web.Response:
        return web.json_response({"error": str(error)}, status=404 if isinstance(error, LookupError) else 409)

    async def _read_run(self, request: web.Request) -> tuple[int, Optional[str], dict, Optional[web.Response]]:
        """The node-ID, unique-ID and sequence of a request to run or to check one, and None; else what refuses it."""
        def refuse(error: str, status: int) -> tuple[int, Optional[str], dict, Optional[web.Response]]:
            return 0, None, {}, web.json_response({"error": error}, status=status)

        body, err = await self._read_json_body(request)
        if err:
            return 0, None, {}, err
        node_id, unique_id = body.get("node_id"), body.get("unique_id")
        if not isinstance(node_id, int) or isinstance(node_id, bool) or not 0 <= node_id <= MAX_NODE_ID:
            return refuse(f"node_id: 0 to {MAX_NODE_ID}", 400)
        if unique_id is not None and not isinstance(unique_id, str):
            return refuse("unique_id: the device's unique-ID, in hex", 400)
        try:
            sequence = normalize_definition(body)
        except ValueError as e:
            return refuse(str(e), 400)
        if not sequence["steps"]:
            return refuse("steps: none to run", 400)
        if not self.session.is_running:
            return refuse("CAN bus not connected", 503)
        # Some steps change nothing: in a session that takes no commands they run, as the Registers tab's reads do.
        changes_nothing = all(step["do"] in READ_ONLY_STEPS for step in sequence["steps"])
        if refused := (listen_only_refusal(self.session) if changes_nothing else command_refusal(self.session)):
            return 0, None, {}, refused
        if isinstance(self.session.scanner.offline, dict):
            return refuse("A raw log plays: nothing can be sent to a node", 409)
        return node_id, unique_id, sequence, None

    async def _stop_sequence(self, request: web.Request) -> web.Response:
        return web.json_response(await self.session.sequence_runner.stop())

    async def _read_sequence(self, request: web.Request) -> tuple[Optional[dict], Optional[web.Response]]:
        """The sequence in the request's body, normalized; else the response saying what is wrong."""
        body, err = await self._read_json_body(request)
        if err:
            return None, err
        try:
            return normalize_definition(body), None
        except ValueError as e:
            return None, web.json_response({"error": str(e)}, status=400)

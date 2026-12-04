"""Sequences: register writes and reads, service calls and restarts, saved to run on a node in a row (see sequences.py).

Handlers of the REST API, which WebSocketServer (websocket_server.py) inherits and routes to."""

from typing import Optional

from aiohttp import web

from api_helpers import MAX_NODE_ID, ApiHandlers, command_refusal, listen_only_refusal
from sequences import MAX_SEQUENCES, MAX_STEPS, RESTART_TIMEOUT_S, UnknownSequence, normalize_definition


class SequencesApi(ApiHandlers):
    """The sequences part of WebSocketServer, which has the session and the rest these use."""

    _LIMITS = {"sequences": MAX_SEQUENCES, "steps": MAX_STEPS, "restart_timeout_s": RESTART_TIMEOUT_S}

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
        body, err = await self._read_json_body(request)
        if err:
            return err
        node_id, unique_id = body.get("node_id"), body.get("unique_id")
        if not isinstance(node_id, int) or isinstance(node_id, bool) or not 0 <= node_id <= MAX_NODE_ID:
            return web.json_response({"error": f"node_id: 0 to {MAX_NODE_ID}"}, status=400)
        if unique_id is not None and not isinstance(unique_id, str):
            return web.json_response({"error": "unique_id: the device's unique-ID, in hex"}, status=400)
        try:
            sequence = normalize_definition(body)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        if not self.session.is_running:
            return web.json_response({"error": "CAN bus not connected"}, status=503)
        # Reads change nothing: in a session that takes no commands they run, as the Registers tab's do.
        reads_only = all(step["do"] == "read" for step in sequence["steps"])
        if refused := (listen_only_refusal(self.session) if reads_only else command_refusal(self.session)):
            return refused
        if isinstance(self.session.scanner.offline, dict):
            return web.json_response({"error": "A raw log plays: nothing can be sent to a node"}, status=409)
        try:
            run = self.session.sequence_runner.start(self.session, node_id, sequence, request.remote, unique_id)
        except LookupError as e:
            return web.json_response({"error": str(e)}, status=404)
        except RuntimeError as e:
            return web.json_response({"error": str(e)}, status=409)
        return web.json_response(run, status=202)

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

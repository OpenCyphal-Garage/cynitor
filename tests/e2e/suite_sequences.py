"""Browser end-to-end tests: the Sequences view. Run through test_landing_page.py, which imports every suite in order."""

import json
import re
import time
from urllib.parse import unquote, urlparse

from harness import answer_dialog, test
from suite_graph import _graph_node

# ── Sequences view ──
#
# Node 50 is selected and the Sequences view opened; _SequencesServer answers
# every /api/* request: the node list, node 50's registers and services, and
# /api/sequences*, whose run each test moves on itself, as the backend would.

NODE = 50
VIEW = "#sequencesContainer"
DESCRIPTION = "uavcan.node.description"
STATUS_ID = "uavcan.pub.status.id"
SEQUENCES_NODES = {"node_count": 1, "nodes": {
    "50": _graph_node(NODE, "org.example.sensor", [7509], [], uid_byte=0x50, servers=[435])}}
EXECUTE_COMMAND = {"service_id": 435, "name": "ExecuteCommand_1_3", "namespace": "uavcan.node",
                   "full_type": "uavcan.node.ExecuteCommand_1_3", "callable": True, "request_fields": [
                       {"name": "command", "type": "saturated uint16", "kind": "primitive"},
                       {"name": "parameter", "type": "saturated uint8[<=255]", "kind": "primitive"}]}


def _write(value, register=DESCRIPTION, reg_type="string"):
    return {"do": "write", "register": register, "type": reg_type, "value": value}


def _check(register=DESCRIPTION, expect=None, reg_type="string"):
    return {"do": "read", "register": register, "type": reg_type, **({} if expect is None else {"expect": expect})}


RESTART = {"do": "restart"}
FACTORY_RESET = {"do": "call", "service_id": 435, "type": "uavcan.node.ExecuteCommand_1_3",
                 "attributes": {"command": {"value": 65532}}, "expect": {"status": 0}}


class _SequencesServer:
    """The backend for node 50: /api/nodes, its registers and services, and /api/sequences*."""

    def __init__(self, *sequences):
        self.sequences = [{"id": f"s{i}", "name": name, "steps": steps} for i, (name, steps) in enumerate(sequences, 1)]
        self.run = None
        self.nodes = SEQUENCES_NODES
        self.requests = []    # (method, path, JSON body) of /api/sequences*
        self.failures = {}    # (method, path) -> (status, error) it answers instead
        self.description = "motor-left"
        self.missing = set()  # registers no node has

    def _answer(self, method, path, body):
        if (method, path) in self.failures:
            status, error = self.failures[(method, path)]
            return {"error": error}, status
        if path == "/api/nodes":
            return self.nodes, 200
        if path == f"/api/registers/{NODE}":
            return {"registers": [{"register_name": DESCRIPTION, "type": "string", "access": "read-write",
                                   "value": self.description}]}, 200
        if path == f"/api/registers/{NODE}/set":
            self.description = body["value"]
            return {"status": "ok", "name": body["name"], "value": body["value"]}, 200
        if path == f"/api/services/{NODE}":
            return {"services": [EXECUTE_COMMAND]}, 200
        if path == f"/api/services/{NODE}/435/call":
            return {"status": "ok", "response": json.dumps({"status": 0, "output": ""}), "latency_ms": 3}, 200
        if path == "/api/sequences":
            if method == "GET":
                return {"sequences": self.sequences, "run": self.run, "limits": {"steps": 100}}, 200
            self.sequences.append({"id": f"s{len(self.sequences) + 1}", "name": body["name"], "steps": body["steps"]})
            return self.sequences[-1], 201
        if path == "/api/sequences/check":
            return {"node_id": body["node_id"], "unique_id": body.get("unique_id"), "error": None, "steps": [
                {**step, "status": "skipped", "detail": f"Node {body['node_id']} has no register '{step['register']}'"}
                if step.get("register") in self.missing else {**step, "status": "pending", "detail": None}
                for step in body["steps"]]}, 200
        if path == "/api/sequences/run":
            self.run = {"name": body["name"], "node_id": body["node_id"], "unique_id": body.get("unique_id"),
                        "client": "127.0.0.1", "state": "checking", "error": None, "started_unix": time.time(),
                        "ended_unix": None, "steps": [{**step, "status": "pending", "detail": None, "result": None}
                                                      for step in body["steps"]]}
            return self.run, 202
        if path == "/api/sequences/stop":
            if self.run and self.run["state"] in ("checking", "running"):
                self.move(["stopped" if s == "running" else s for s in self.statuses()], "stopped", "Stopped")
            return self.run, 200
        match = re.fullmatch(r"/api/sequences/([^/]+)", path)
        seq = next((s for s in self.sequences if match and s["id"] == match[1]), None)
        if seq is None:
            return {"error": "No such sequence"}, 404
        if method == "DELETE":
            self.sequences.remove(seq)
            return {"deleted": seq["id"]}, 200
        for number, step in enumerate(body["steps"]):  # one of the checks the backend makes
            if step.get("min", 0) > step.get("max", step.get("min", 0)):
                return {"error": f"steps[{number}].min: more than max"}, 400
        seq.update(name=body["name"], steps=body["steps"])
        return seq, 200

    def statuses(self):
        return [step["status"] for step in self.run["steps"]]

    def move(self, statuses, state="running", error=None, details=()):
        """The run's steps to `statuses`, and the run to `state`: what the backend's run does as it goes."""
        ended = state not in ("checking", "running")
        for step, status, detail in zip(self.run["steps"], statuses, [*details, *[None] * len(statuses)]):
            step.update(status="not_run" if ended and status == "pending" else status, detail=detail)
        self.run.update(state=state, error=error)
        if ended:
            self.run["ended_unix"] = self.run["started_unix"] + 2

    async def handle(self, route):
        request = route.request
        path = unquote(urlparse(request.url).path)
        body = request.post_data_json if request.post_data else None
        if path.startswith("/api/sequences"):
            self.requests.append((request.method, path, body))
        answer, status = self._answer(request.method, path, body)
        await route.fulfill(json=answer, status=status, headers={"Access-Control-Allow-Origin": "*"})

    def changes(self):
        """The requests that changed a sequence, without the GETs the tab polls with."""
        return [(method, path, body) for method, path, body in self.requests if method != "GET"]


async def sequences_open(page, server, can=True):
    """Node 50 chosen selected and the Sequences view open, `server` its backend, CAN connected or not."""
    await page.route("**/api/**", server.handle)
    await page.evaluate(f"""async () => {{
        state.dashboardConnected = true;
        state.canConnected = {json.dumps(can)};
        await getAllNodes();
        setSelectedNode({NODE});
    }}""")
    await _view(page, "Sequences")
    await page.wait_for_selector(f"{VIEW} .seq-view, {VIEW} .svc-state", timeout=5000)


async def sequences_close(page, server):
    await _view(page, "Nodes")
    await _tab(page, "publishers")
    await page.evaluate("""() => {
        if (el('confirmDialog').open) el('confirmDialog').close();
        state.sequenceAdding = null;
        renderSequenceAdding();
        Object.assign(state, {sequences: [], sequenceRun: null, sequenceOpen: null, sequenceNodeId: null, listenOnly: false, noCommands: false});
        REG_CACHE.clear();
        state.serviceSchemas.clear();
        sequenceForm = null;
        el('sequencesContainer').replaceChildren();
        clearSelectedNode();
        state.dashboardConnected = false;
        state.canConnected = false;
        state.latestNodesPayload = null;
        renderNodesTable();
        _writeSettingsNow();
    }""")
    await page.unroute("**/api/**", server.handle)


async def _tab(page, name):
    await page.locator(f'.detail-tab[data-tab="{name}"]').click()


async def _view(page, name):
    await page.locator(f"#viewTab{name}").click()


async def _add_step(page, kind, choose=None, **fields):
    """A step added in the form: its kind, the lists to choose from first, and the fields to type in."""
    form = page.locator(f"{VIEW} .seq-form")
    await form.locator("[name='do']").select_option(kind)
    for name, value in (choose or {}).items():
        await form.locator(f"[name='{name}']").select_option(value)
    for name, value in fields.items():
        await form.locator(f"[name='{name}']").fill(value)
    count = await page.locator(f"{VIEW} .seq-step").count()
    await form.locator("[type='submit']").click()
    await page.locator(f"{VIEW} .seq-step[data-index='{count}']").wait_for(timeout=3000)


def _card(page, name):
    return page.locator(f"{VIEW} .seq-card", has_text=name)


async def _wait_text(page, selector, text, timeout=5000):
    await page.locator(selector, has_text=text).first.wait_for(timeout=timeout)


async def _run_buttons(page):
    return await page.evaluate("""() => Object.fromEntries([...document.querySelectorAll('#sequencesContainer .seq-card')]
        .map((card) => [card.querySelector('.seq-name').textContent, card.querySelector('[data-action=run]').disabled]))""")


@test("Sequences: a new sequence takes steps by doing them in the Nodes view, a register write and a restart that succeed on the node, each saved as it comes")
async def _(page):
    server = _SequencesServer()
    await sequences_open(page, server)
    try:
        await _wait_text(page, VIEW, "No sequences yet")
        await page.locator(f"{VIEW} [data-action='new']").click()
        await page.locator("#confirmDialogInput").fill("Commission")
        await answer_dialog(page)
        await page.locator(f"{VIEW} [data-action='record']").click()
        strip = page.locator("#sequenceAdding")
        await strip.wait_for(state="visible", timeout=3000)
        said_first = await page.inner_text("#sequenceAddingText")

        await _tab(page, "registers")
        await page.locator("#selectedNodeContent .reg-value-input").fill("motor-right")
        await page.locator("#selectedNodeContent .reg-save-btn").click()
        await answer_dialog(page)
        await _wait_text(page, "#sequenceAddingText", "(1 so far)")

        await _tab(page, "servers")
        await page.locator("#selectedNodeContent [data-node-command='65535']").click()
        await answer_dialog(page)
        await _wait_text(page, "#sequenceAddingText", "(2 so far)")

        await page.locator("#sequenceAddingDone").click()  # back to the sequence, its steps showing
        await page.locator(f"{VIEW} .seq-step").nth(1).wait_for(timeout=3000)
        count = await page.inner_text(f"{VIEW} .seq-count")
        left = await strip.is_visible()
    finally:
        await sequences_close(page, server)
    assert '"Commission" (0 so far)' in said_first, f"The strip says: {said_first}"
    assert server.changes() == [
        ("POST", "/api/sequences", {"name": "Commission", "steps": []}),
        ("PUT", "/api/sequences/s1", {"name": "Commission", "steps": [_write("motor-right")]}),
        ("PUT", "/api/sequences/s1", {"name": "Commission", "steps": [_write("motor-right"), RESTART]})], \
        f"Saved: {server.changes()}"
    assert count == "2 steps" and not left, f"Its card counts {count}; the strip still shows: {left}"


@test("Sequences: a step of every kind is added in the form, which suggests what the node has and says what is wrong")
async def _(page):
    server = _SequencesServer(("Commission", []))
    await sequences_open(page, server)
    form = page.locator(f"{VIEW} .seq-form")
    try:
        await _card(page, "Commission").locator("[data-action='toggle']").click()
        await page.locator(f"{VIEW} [data-action='add']").click()
        await page.locator("#seqRegisters option").first.wait_for(state="attached", timeout=3000)
        suggested = await page.locator("#seqRegisters option").evaluate_all("(options) => options.map((o) => o.value)")
        await form.locator("[name='register']").fill(STATUS_ID)
        await form.locator("[name='type']").select_option("natural16")
        await form.locator("[name='value']").fill("abc")
        await form.locator("[type='submit']").click()
        await _wait_text(page, f"{VIEW} .tn-form-error", "abc")
        refused = server.changes()
        await form.locator("[name='required']").check()
        await _add_step(page, "write", {"type": "natural16"}, register=STATUS_ID, value="1800")
        await _add_step(page, "read", {"condition": "equals"}, register=DESCRIPTION, expect="left")
        await _add_step(page, "wait", seconds="0.5")
        await _add_step(page, "restart", timeout_s="60")
        await _add_step(page, "publishes", {"condition": "range"}, subject="temperature", field="kelvin", min="280",
                        max="300", min_hz="5")
        await _add_step(page, "subscribes", subject="1310")
        await form.locator("[name='do']").select_option("call")
        await form.locator("[name='service'] option").first.wait_for(state="attached", timeout=3000)
        await _add_step(page, "call", {"service": "435 uavcan.node.ExecuteCommand_1_3"}, request='{"command": 65530}')
        # What the form cannot tell is wrong, the server does.
        await form.locator("[name='do']").select_option("read")
        await form.locator("[name='register']").fill("gain")
        await form.locator("[name='condition']").select_option("range")
        await form.locator("[name='min']").fill("9")
        await form.locator("[name='max']").fill("1")
        await form.locator("[type='submit']").click()
        await _wait_text(page, f"{VIEW} .tn-form-error", "min: more than max")
        shown = await page.locator(f"{VIEW} .seq-step-what").all_inner_texts()
    finally:
        await sequences_close(page, server)
    assert suggested == [DESCRIPTION] and refused == [], f"Suggested {suggested}; saved with a wrong value: {refused}"
    assert server.sequences[0]["steps"] == [
        {**_write("1800", STATUS_ID, "natural16"), "required": True},
        {"do": "read", "register": DESCRIPTION, "expect": "left"}, {"do": "wait", "seconds": 0.5},
        {"do": "restart", "timeout_s": 60},
        {"do": "publishes", "port": "temperature", "field": "kelvin", "min": 280, "max": 300, "min_hz": 5},
        {"do": "subscribes", "subject_id": 1310},
        {"do": "call", "service_id": 435, "type": "uavcan.node.ExecuteCommand_1_3",
         "attributes": {"command": {"value": 65530}}}], f"Saved: {server.sequences[0]['steps']}"
    assert shown == [f"{STATUS_ID} = 1800", f"{DESCRIPTION} = left", "0.5 s", "then wait until the node is back within 60 s",
                     "port temperature: kelvin 280 to 300, 5 or more Hz", "subject 1310",
                     "435 uavcan.node.ExecuteCommand.1.3 command=65530"], f"Shown: {shown}"


@test("Sequences: a step is edited, its other settings kept; steps move and go; a check is added for each register written")
async def _(page):
    server = _SequencesServer(("Commission", [{**_write("1800", STATUS_ID, "natural16"), "required": True}, RESTART]))
    await sequences_open(page, server)
    try:
        await _card(page, "Commission").locator("[data-action='toggle']").click()
        await page.locator(f"{VIEW} [aria-label='Edit step 1']").click()
        value = page.locator(f"{VIEW} .seq-form [name='value']")
        await value.fill("1801")
        await page.wait_for_timeout(1300)  # the view polls meanwhile: the form stays as it is
        await value.press("Enter")
        await page.locator(f"{VIEW} .seq-form").wait_for(state="detached", timeout=3000)
        await page.locator(f"{VIEW} [data-action='checks']").click()
        await page.wait_for_function("state.sequences[0]?.steps.length === 3", timeout=3000)
        await page.locator(f"{VIEW} [aria-label='Move step 3 up']").click()
        await page.wait_for_function("state.sequences[0]?.steps[1].do === 'read'", timeout=3000)
        await page.locator(f"{VIEW} [aria-label='Remove step 3']").click()
        await page.wait_for_function("state.sequences[0]?.steps.length === 2", timeout=3000)
        await _card(page, "Commission").locator("[data-action='delete']").click()
        said = await answer_dialog(page)
        await _wait_text(page, VIEW, "No sequences yet", timeout=3000)
    finally:
        await sequences_close(page, server)
    write, check = {**_write("1801", STATUS_ID, "natural16"), "required": True}, _check(STATUS_ID, "1801", "natural16")
    assert [(method, body and body["steps"]) for method, _, body in server.changes()] == [
        ("PUT", [write, RESTART]), ("PUT", [write, RESTART, check]), ("PUT", [write, check, RESTART]),
        ("PUT", [write, check]), ("DELETE", None)], f"Saved: {server.changes()}"
    assert said.startswith("Delete sequence Commission"), f"Delete asked: {said}"


@test("Sequences: the node to run on is picked in the view, and the dialog says which steps it will skip")
async def _(page):
    server = _SequencesServer(("Commission", [_write("x"), _write("5", "motor.gain", "real32")]))
    server.missing = {"motor.gain"}
    server.nodes = {"node_count": 2, "nodes": {**SEQUENCES_NODES["nodes"], "61": _graph_node(
        61, "org.example.motor", [7509], [], uid_byte=0x61, servers=[435])}}
    await sequences_open(page, server)
    try:
        first = await _card(page, "Commission").locator("[data-action='run']").inner_text()
        await page.locator("#sequenceNode").select_option("61")
        await _card(page, "Commission").locator("[data-action='run']").click()
        await page.locator("#confirmDialog").wait_for(state="visible", timeout=3000)
        rows = await page.evaluate("[...el('confirmDialogRows').children].map((e) => e.textContent)")
        said = await answer_dialog(page)
        await page.locator(f"{VIEW} .seq-run [data-action='stop']").wait_for(timeout=3000)
        server.move(["ok", "skipped"], "done", details=['holds "x"', "Node 61 has no register 'motor.gain'"])
        await _wait_text(page, ".seq-run-state", "done, 1 skipped, in 2.0 s")
        marks = await page.locator(f"{VIEW} .seq-run-step .seq-mark").all_inner_texts()
        # Refused before it is asked for: there is nothing to confirm.
        server.failures[("POST", "/api/sequences/check")] = (409, "Node 61 is offline")
        await _card(page, "Commission").locator("[data-action='run']").click()
        await _wait_text(page, ".toast", '"Commission" did not run: Node 61 is offline')
    finally:
        await sequences_close(page, server)
    assert first.lower() == "run on node 50", f"At first, the node selected: {first}"
    assert "node 61" in said and "1 of its 2 steps will be skipped" in said, f"The dialog: {said}"
    assert rows == ["1 write", f"{DESCRIPTION} = x", "2 write", "skipped: Node 61 has no register 'motor.gain'"], rows
    assert marks == ["✓", "–"], f"Marks: {marks}"
    asked = [(path, body["node_id"], body["unique_id"]) for _, path, body in server.changes()]
    assert asked == [("/api/sequences/check", 61, "61" * 16), ("/api/sequences/run", 61, "61" * 16),
                     ("/api/sequences/check", 61, "61" * 16)], f"Asked: {asked}"


@test("Sequences: a run is confirmed in a dialog that lists its steps and names the device, then marks each step as it goes")
async def _(page):
    steps = [_write("commissioned"), _check(expect="commissioned"), RESTART, FACTORY_RESET]
    server = _SequencesServer(("Commission", steps))
    await sequences_open(page, server)
    try:
        await _card(page, "Commission").locator("[data-action='run']").click()
        await page.locator("#confirmDialog").wait_for(state="visible", timeout=3000)
        rows = await page.evaluate("[...el('confirmDialogRows').children].map((e) => e.textContent)")
        said = await answer_dialog(page)
        stop = page.locator("#sequencesContainer .seq-run [data-action='stop']")
        await stop.wait_for(timeout=3000)
        run_off = await _run_buttons(page)
        server.move(["ok", "running", "pending", "pending"], details=['holds "commissioned"'])
        await _wait_text(page, ".seq-run-state", "step 2 of 4")
        server.move(["ok", "ok", "ok", "ok"], "done", details=['holds "commissioned"', 'holds "commissioned"',
                                                              "back after 0.4 s", "answered status 0"])
        await _wait_text(page, ".seq-run-state", "done in 2.0 s")
        marks = await page.locator("#sequencesContainer .seq-run-step .seq-mark").all_inner_texts()
        run_on, stops = await _run_buttons(page), await stop.count()
        await _view(page, "Nodes")
        polled = len(server.requests)
        await page.wait_for_timeout(2500)
        polled_away = len(server.requests) - polled
    finally:
        await sequences_close(page, server)
    assert rows == ["1 write", f"{DESCRIPTION} = commissioned", "2 check", f"{DESCRIPTION} = commissioned",
                    "3 restart", "then wait until the node is back",
                    "4 call", "435 uavcan.node.ExecuteCommand.1.3 command=65532 → status 0"], f"The dialog's rows: {rows}"
    assert said.startswith("Run sequence Commission node 50"), f"The dialog: {said}"
    assert server.changes()[1] == ("POST", "/api/sequences/run", {
        "node_id": NODE, "unique_id": "50" * 16, "name": "Commission", "steps": steps}), f"Ran: {server.changes()}"
    assert run_off == {"Commission": True} and run_on == {"Commission": False}, \
        f"Run off while it runs, back after: {run_off}, {run_on}"
    assert marks == ["✓", "✓", "✓", "✓"] and stops == 0, f"Marks {marks}, Stop buttons left {stops}"
    assert polled_away <= 1, f"{polled_away} requests to /api/sequences with another view open"


@test("Sequences: Stop ends the run and says why; a run that fails, started elsewhere, shows which step failed and that the rest did not run")
async def _(page):
    server = _SequencesServer(("Commission", [_write("x"), _check(expect="x")]))
    await sequences_open(page, server)
    try:
        await _card(page, "Commission").locator("[data-action='run']").click()
        await answer_dialog(page)
        stop = page.locator("#sequencesContainer .seq-run [data-action='stop']")
        await stop.wait_for(timeout=3000)  # the run started
        server.move(["running", "pending"])
        await _wait_text(page, ".seq-run-state", "step 1 of 2")
        await stop.click()
        await _wait_text(page, ".seq-run-state", "stopped in 2.0 s")
        stopped = await page.inner_text("#sequencesContainer .seq-run-error")
        stopped_marks = await page.locator("#sequencesContainer .seq-run-step .seq-mark").all_inner_texts()

        server.run = {**server.run, "name": "From a script", "started_unix": time.time(), "ended_unix": None}
        server.move(["failed", "not_run"], "failed", 'Step 1: holds "motor-left", not "x"', ['holds "motor-left", not "x"'])
        await _wait_text(page, ".seq-run-title", "From a script")
        failed = await page.inner_text("#sequencesContainer .seq-run-error")
        failed_marks = await page.locator("#sequencesContainer .seq-run-step .seq-mark").all_inner_texts()
    finally:
        await sequences_close(page, server)
    assert ("POST", "/api/sequences/stop", None) in server.changes(), f"Stop sent: {server.changes()}"
    assert (stopped, stopped_marks) == ("Stopped", ["■", ""]), f"Stopped: {stopped}, {stopped_marks}"
    assert failed == 'Step 1: holds "motor-left", not "x"' and failed_marks == ["✕", ""], \
        f"Failed: {failed}, {failed_marks}"


@test("Sequences: a node that comes back from a restart on another node-ID stays the one picked, its run in view, and the one steps are added from")
async def _(page):
    server = _SequencesServer(("Commission", [_write("x"), RESTART]))
    await sequences_open(page, server)
    try:
        await _card(page, "Commission").locator("[data-action='toggle']").click()
        await page.locator(f"{VIEW} [data-action='record']").click()
        await _view(page, "Sequences")
        await _card(page, "Commission").locator("[data-action='run']").click()
        await answer_dialog(page)
        await page.locator("#sequencesContainer .seq-run [data-action='stop']").wait_for(timeout=3000)
        server.nodes = {"node_count": 1, "nodes": {
            "61": _graph_node(61, "org.example.sensor", [7509], [], uid_byte=0x50, servers=[435])}}
        server.run["node_id"] = 61
        server.move(["ok", "ok"], "done", details=['holds "x"', "back after 0.4 s, on node 61"])
        await page.evaluate("getAllNodes()")
        await _wait_text(page, ".seq-run-state", "done in 2.0 s")
        selected = await page.evaluate("state.selectedNodeId")
        run_on = await page.inner_text("#sequencesContainer .seq-run-node")
        button = await _card(page, "Commission").locator("[data-action='run']").inner_text()
        strip = await page.evaluate("el('sequenceAddingText').textContent")
    finally:
        await sequences_close(page, server)
    assert (selected, run_on, button.lower()) == (61, "on node 61", "run on node 61"), f"Then: {selected}, {run_on}, {button}"
    assert "succeeds on node 61" in strip, f"The strip says: {strip}"


@test("Sequences: Run is off, the toolbar saying why, with CAN down, a session that listens only or takes no commands, or the node offline")
async def _(page):
    server = _SequencesServer(("Commission", [_write("x"), _check()]), ("Checks", [_check()]))
    await sequences_open(page, server, can=False)
    said = {}
    try:
        await _card(page, "Checks").wait_for(timeout=3000)
        for case, flags in [("CAN down", ""), ("listens only", "state.canConnected = true; state.listenOnly = true;"),
                            ("no commands", "state.listenOnly = false; state.noCommands = true;"),
                            ("offline", "state.noCommands = false; getSelectedNode().has_disappeared = true;")]:
            await page.evaluate(f"() => {{ {flags} drawSequences(); }}")
            said[case] = (await page.inner_text("#sequencesContainer .seq-hint"), await _run_buttons(page))
    finally:
        await sequences_close(page, server)
    assert said["CAN down"] == ("Connect CAN to run a sequence.", {"Commission": True, "Checks": True}), said["CAN down"]
    assert said["listens only"] == ("The session listens only: no sequence runs.",
                                    {"Commission": True, "Checks": True}), said["listens only"]
    assert said["no commands"] == ("The session takes no commands: only sequences of checks run.",
                                   {"Commission": True, "Checks": False}), said["no commands"]
    assert said["offline"] == ("Node 50 is offline.", {"Commission": True, "Checks": True}), said["offline"]


@test("Sequences: a list that cannot be read says why, and Retry reads it")
async def _(page):
    server = _SequencesServer(("Commission", [_check()]))
    server.failures[("GET", "/api/sequences")] = (500, "sequences.json could not be read")
    await sequences_open(page, server)
    try:
        await _wait_text(page, "#sequencesContainer .svc-state", "Could not load")
        said = await page.inner_text("#sequencesContainer .svc-state")
        del server.failures[("GET", "/api/sequences")]
        await page.locator("#sequencesContainer [data-action='retry']").click()
        await _card(page, "Commission").wait_for(timeout=3000)
    finally:
        await sequences_close(page, server)
    assert "Could not load the sequences" in said and "sequences.json could not be read" in said, f"It said: {said}"

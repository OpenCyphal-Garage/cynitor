# Cynitor — Technical Reference

For developers working on Cynitor itself. User-facing intro: [README.md](README.md). API specifics: [WEBSOCKET_README.md](WEBSOCKET_README.md).

## Architecture

```
 CAN Bus (vcan0, slcan0, ...)
       |
       v
 +------------------+     asyncio.Queue     +--------------------+
 |   ScannerNode    | ---------------------> | TelemetryManager   |
 |                  |     (JSON events)      |                    |
 | - heartbeat sub  |                        | - caches latest    |
 | - port list sub  |                        |   by subject_id    |
 | - per-publisher  |                        |   and node_id      |
 |   subscribers    |                        | - broadcasts to    |
 | - service clients|                        |   all subscribers  |
 +------------------+                        +--------------------+
                                                |       |
                                                v       v
                                       WebSocketServer  EventLogger
                                       (aiohttp :8080)  (SQLite)
                                          |   |   |
                            static files  |   |   | WebSocket /ws
                                 + REST   |   |   |
                                          v   v   v
                                         +-----------+
                                         |  Browser  |
                                         +-----------+
```

One process serves everything: the REST API, the WebSocket stream, and the dashboard's own files. A deployment is that binary plus a browser.

The pipeline is unidirectional from bus to browser. The backend is event-pushed; the frontend pulls structural data (`/api/nodes`, `/api/status`) on a poll interval and consumes the live event stream over WebSocket.

During frontend development the dashboard is often served separately on `:5500` so it can be reloaded without restarting the backend. That is the only case where two ports are involved, and it is why `website/config.js` exists: served from the backend it is replaced by a generated version naming the API origin and the server's version (shown in the sidebar footer), while the static-server copy is an empty placeholder that leaves the built-in default in place.

## Backend

All backend code lives in `server/`. Python 3.10+, asyncio, aiohttp, pycyphal.

### Lifecycle

```
CANHub.start()             Non-SocketCAN only: open the adapter once, pick a free node-ID
        |
prepare_runtime()          Set env vars, compile DSDL via nnvg
        |
ScannerNode()              Begin CAN network discovery
        |
NodeIdAllocator()          Only if asked for (--allocator, or "allocator" on connect): answer node-ID requests from the scanner's node
        |
TelemetryManager.start()   Consume scanner events, cache + broadcast
        |
WebSocketServer.start()    REST + WebSocket on :8080
        |
EventLogger.start()        SQLite persistence
```

### Components

| File | Role |
|------|------|
| `main.py` | Entry point, lifecycle orchestration, two startup modes (direct vs selection) |
| `scanner_node.py` | CAN network discovery: heartbeat + port list subscriptions, a permanent `uavcan.diagnostic.Record` subscription (fixed subject 8184, which no register names), dynamic per-subject subscribers (one decoded type per subject; a publisher advertising another is a `type_conflict`), per-service clients, service schema introspection with STANDARD_SERVICES fallback (including ExecuteCommand), restart vs. node-ID conflict detection from heartbeat uptimes |
| `scanner_registers.py` | The scanner's register part (`ScannerRegisters`, which `ScannerNode` inherits): the ports a node names in its registers, read when it is registered; all its registers listed; one read (`read_register`) or written, a write checked first by `check_register_write`, which a sequence calls for each of its writes before any is sent |
| `scanner_services.py` | The scanner's service part (`ScannerServices`, likewise): a client for every service a node serves, the request schemas for the Services tab, the calls, and the reading of calls heard on the bus |
| `node_info.py` | Per-node lifecycle state: appearance, last-heartbeat timestamp, disappearance threshold (>1.1s), port lists, GetInfo response |
| `telemetry_manager.py` | Event router: maintains `latest_by_subject` and `latest_by_node` caches, broadcasts to subscriber queues |
| `websocket_server.py` | aiohttp HTTP+WS server, REST endpoints, per-client WebSocket filtering, periodic metrics broadcast, node history and service call history endpoints; also serves `website/` so one binary hosts both the API and the dashboard; refuses API and event-stream requests from browser pages of other sites (`_browser_request_allowed`) |
| `api_*.py` | The REST API's handlers, a module a part of the API, each a class `WebSocketServer` inherits: `api_can.py` (status, adapters, connect and disconnect, transport diagnostics), `api_rawlogs.py`, `api_testnodes.py`, `api_sequences.py`, `api_firmware.py`, `api_nodes.py` (nodes, latest messages, subject types, services, registers, history, identities; its register write and service call, each noted in the node's history, are module functions a sequence's steps use too), `api_recordings.py` (recordings, their export and replay), `api_dsdl.py`; `api_helpers.py` has what they share. Every route is still listed in one place, `websocket_server.py:_setup_routes`, and they log under one name, `websocket_server` |
| `event_logger.py` | SQLite persistence with batch writes, `asyncio.to_thread` for non-blocking I/O, configurable retention, node lifecycle history (30-day), service call history with response bodies; the layout's version in SQLite's `user_version` (a newer one is warned of) |
| `allocator.py` | Cynitor's plug-and-play node-ID allocator (`NodeIdAllocator`), off unless asked for. Runs on the scanner's node, so it takes no node-ID of its own; gives a node-ID no node has used on the bus in the session (`CANSession._node_ids_seen`), the same one to a node that asks again; its table lasts for the session; answers no more once another allocator answers a request |
| `cpu_load.py` | The server's own CPU use (`ProcessCpu`, from `time.process_time`), sent in the `metrics` message and `/api/status` for the dashboard to show |
| `transfer_rates.py` | Message rates from CAN frames (`TransferRates`): each transfer's last frame is counted by the subject-ID and node-ID in its CAN ID, on the thread the frames come on (a hub listener, or a SocketCAN tap the kernel passes message frames only). Used while decoding on demand (`CANSession.set_decode_on_demand`), when the scanner listens only to the subjects watched or recorded (`ScannerNode.set_decoding`) and reports the others' rates as `undecoded` events |
| `can_config.py` | Interface-spec and bitrate rules: bare names mean SocketCAN, `sim:classic` and `sim:fd` the simulated buses (at rates of their own, `SIM_BUSES`), `--bitrate` is required for anything else, `media_settings` gives a session's transports their MTU and bitrate (one number, or arbitration and data for CAN FD); which adapters can run CAN FD, at which data bitrates where they have presets (slcan's 2 and 5 Mbit/s), and whether a SocketCAN interface is set up for it |
| `on_demand.py` | `OnDemandDecoding`, held by the session as `on_demand`: while decoding on demand runs, a tap counts every message frame (`transfer_rates`), the scanner decodes only the subjects a dashboard watches or a recording takes, and each second the others' rates go out as `undecoded` events |
| `events.py` | `SubjectEvent`, the shape of the event a subject message becomes, from the scanner through the telemetry cache and broadcast to the event logger; declared so that the type check holds each side to it |
| `bus_load.py` | `BusLoadMonitor`: bus load on SocketCAN from can-utils' `canbusload`, run as a child process (behind the hub, `can_hub.HubBusLoad` counts instead); unknown on CAN FD where that `canbusload` counts Classic frames only |
| `can_link.py` | SocketCAN interfaces as the kernel shows them: `discover_can_interfaces` (sysfs and `ip link`) and `get_can_link_diagnostics` (the controller's state and error counters from `ip -details -statistics`); used by the session and the CAN API, so neither imports the other |
| `session_rawlog.py` | `RawLogging`, held by the session as `raw_logs`: the raw log being written (`active`), started and stopped through the API, behind the hub from its forwarding loops and on SocketCAN from a listen-only socket; stopping writes the sidecar with what the session knew of the bus. Playing one back is the session's (`play_raw_log`), as it connects |
| `session_subjects.py` | `UserSubjectTypes`, held by the session as `user_types`: the types the user set for subjects no register names (`PUT /api/subjects/{id}/type`), saved in the data folder and applied on each connect, and `guess`, which listens to an undecoded subject and ranks the compiled types its payloads fit (`type_guess`) |
| `session_errors.py` | `SessionBusy`, the error a connect raises while a session or a replay runs, which the API answers with 409 |
| `can_discovery.py` | Lists the adapters the dashboard offers besides SocketCAN: python-can vendor detection (PEAK, Kvaser, Vector, IXXAT), and off Linux a gs_usb USB scan, each device asked whether its firmware does CAN FD, and slcan serial ports by USB ID; cached for 10 s in `AdapterCatalog`. The simulated buses are listed on every OS (`simulated_adapters`) |
| `can_hub.py` | Opens a non-SocketCAN adapter once and bridges it to an in-process python-can `virtual` channel that the node-ID picker, the scanner and the test nodes all open instead; also picks Cynitor's node-ID from heartbeats on that channel; for those adapters it also opens CAN FD adapters with pycyphal's parameters, where pycyphal has them (slcan takes its two rates as a `BitTimingFd`); gs_usb adapters, Classic CAN and CAN FD, go through `gs_usb_fd`. It measures bus load (`HubBusLoad`, from forwarded frames' time on the wire, counted as canbusload counts: worst-case stuffing, CAN FD data phase at the data rate) and counts error frames. Frames its driver stamped more than `LATE_FRAME_S` before the hub read them waited in the driver's queue, where losses go uncounted: they are counted (`adapter_frames_read_late`), warned of once a minute, and keep nodes from being called offline meanwhile. A driver whose read fails, as when the adapter is unplugged, ends the hub with the driver's reason |
| `gs_usb_fd.py` | Cynitor's driver for candleLight (gs_usb) adapters, Classic CAN and CAN FD, in place of python-can's gs_usb, which runs Classic CAN only and keeps no limit on frames in flight (a burst of a few dozen wedged a CANnectivity adapter until it was unplugged): `GsUsbFdBus` is a python-can bus speaking the protocol as the Linux driver does: at most `TX_WINDOW` (10) frames in flight, each with an echo ID of its own, the next sent once one is echoed; what the device still holds from an earlier session read off at open; the CAN FD extensions (data-phase timing limits and request, the FD mode flag, 64-byte frames); echoes dropped; a receive overflow reported as SocketCAN's error frame. `fd_bit_timing` and `classic_bit_timing` take python-can's timings that the device's limits admit, for the sample points the Linux kernel uses (`sample_point`: 87.5 % up to 500 kbit/s, 80 % up to 800 kbit/s, 75 % above), so that an adapter's frames are taken on Windows by the nodes that take them on Linux; `read_capability` also tells discovery whether a device's firmware does CAN FD. pyusb is optional at import, as only Windows installs it |
| `startup_setup.py` | DSDL compilation via `nnvg`, and the paths that make the compiled types importable (`PYCYPHAL_PATH`, `CYPHAL_PATH`, `PYTHONPATH`). It sets no CAN setting: the session keeps its bus, rates and node-ID itself (`CANSession.node_id`, `_media`) and builds its transports from them (`CANSession._transport`); the node-ID is picked from heartbeats per bus (`_pick_node_id`) unless the user fixed one with `UAVCAN__NODE__ID`, read once at start |
| `node_identity_map.py` | Bidirectional `unique_id ↔ node_id` mapping with displacement detection, snapshot storage, and SQLite-backed persistence |
| `data_dir.py` | The data folder: per-user default per OS (`STATE_DIRECTORY` under systemd), `--data-dir` / `CYNITOR_DATA_DIR` override, and the one-time move of databases an earlier version left in the working directory, each with its `-wal`/`-shm` files |
| `config_file.py` | `cynitor.toml`, the options in a file for a server started without a command line: found at `--config` / `CYNITOR_CONFIG`, else next to the executable (`$APPIMAGE`'s folder for an AppImage), else in the data folder; checked (`SETTINGS`: each setting's type and the option's argparse dest, or the variable it stands for); applied as the parser's defaults, so the command line overrides it, and the environment overrides the settings that stand for a variable. `TEMPLATE` is what a first start and `--write-config` write, owner-only |
| `log_store.py` | In-memory deque (max 5000) fed by a `logging.Handler`, HTTP access lines left out; exposed via `/api/logs` |
| `dsdl_manager.py` | DSDL discovery, namespace tree, source/compiled state, custom-type CRUD in the data folder (`dsdl/custom`, compiled to `dsdl/compiled`), compilation in-process via `pycyphal.dsdl.compile` (no `nnvg`, so it works frozen); `read_model` gives a type as pydsdl reads it from its source, kept until types change |
| `raw_log.py` | Raw CAN logs: `RawLog` writes frames to a candump `.log` file (python-can's `CanutilsLogWriter`, behind a lock), `SocketcanTap` is the listen-only second socket that feeds it on SocketCAN; behind the hub, `CANHub.on_frame` feeds it. Started and stopped by `CANSession.start_raw_log` / `stop_raw_log`, which also writes the `.types.json` sidecar (subject types, servers, names, bitrates). `LogPlayer` is a python-can bus that plays a log at its pace ÷ speed; `CANSession.play_raw_log` opens it through the hub, with the scanner in `offline` mode taking ports from the sidecar instead of asking nodes |
| `cyphal_v11.py` | Noticing Cyphal v1.1 traffic, which this v1.0 stack drops: `is_v11_transfer_start` recognises the first frame of a v1.1 message transfer, `V11Traffic` counts transfers, nodes and subject-IDs for `/api/status`. Fed by `CANHub` behind the hub, and on SocketCAN by a `SocketcanTap` with a kernel filter (`SOCKETCAN_FILTER`) |
| `bus_errors.py` | Errors on the bus, said once: `BusErrors` follows the controller's state and error counters as the session's health check samples them every 3 s (SocketCAN's from iproute2, the hub's counters otherwise), logs a line when errors start and one when they stop, and gives `/api/status` its `bus_errors`. Drops pycyphal's line per error-frame state bit |
| `firmware.py` | Firmware updates: `FirmwareServer` answers `uavcan.file.Read` (only that, from the data folder's `firmware/`) on the scanner's node and follows each update's progress; `send_update_command` sends ExecuteCommand BEGIN_SOFTWARE_UPDATE. `CANSession.begin_firmware_update` ties them together |
| `type_guess.py` | Guessing a subject's type: `rank_types` keeps the compiled message types every sampled payload round-trips through exactly (CAN FD frame padding allowed) and ranks them by plausible values, custom first, fixed-port last. Payloads come from `ScannerNode.sample_subject` (a transport-level input session); `ScannerNode.set_subject_type` and `CANSession.set_subject_type` apply and save the chosen type (`subject_types.json`) |
| `replay.py` | Recording-replay engine: streams `recording_events` rows back through subscriber queues at controlled speed; mirrors `TelemetryManager`'s broadcast shape so the WS handler picks one source per session (telemetry XOR replay) |
| `simulation.py` | The simulated bus: `SimulatedBus` is a python-can `virtual` channel of its own, which the hub opens as it would an adapter (`open_wire`), and the demo devices run on, each with a pycyphal transport on it (`make_transport`). Started last in `connect`, so that they join a bus Cynitor already watches, and stopped first in `_teardown` |
| `demo_devices.py` | The demo nodes, on whatever transports they are given: on the simulated bus, and through `tools/demo_nodes.py` on a bus of one's own. A sensor (node 50) whose subjects are named in registers or not, with text, diagnostics, a restart and a firmware update it reads as a bootloader does; and a twin on its node-ID for a conflict |
| `testnodes.py` | Test nodes, made in the Test nodes tab: `value_schema` describes a message type for the dashboard's editor, `check_value` and `evaluate` check a value and give it at a moment (constants and waveforms, each number rounded and clamped to its field), `normalize_definition` checks a whole node. `TestNodeManager` keeps them in `test_nodes.json` and runs them as pycyphal nodes (`_Running`, registers naming each publisher's subject-ID and type) on `TestNodeBus`, which `CANSession` attaches on connect: a transport per node-ID on the session's bus (the hub's channel, or a SocketCAN socket of its own), whether that bus is simulated, and the node-IDs in use. A node that sets no node-ID is given a free one at each start (`_node_id_for`): the one it had last time while that is free (`assigned_node_id`, kept with its definition), else the first free from 100 up. Safety: on a real bus a start needs confirmation (`ConfirmationRequired`), a node-ID in use refuses it, rates are capped per publisher and in total, and `detach` stops every one when CAN disconnects |
| `sequences.py` | Saved sequences: `normalize_definition` says what one may hold, `SequenceStore` keeps them in `sequences.json` |
| `sequence_runner.py` | Runs a sequence on a node as a task, one at a time (`SequenceRunner`). `_look_up` checks every step against the node first (registers read, services looked up, requests built but not sent), marking those it has nothing for as skipped (`NotOnNode`); `check()` does only that. Then each step goes through its function in `_DO`, writes and calls through `api_nodes`' noted ones, stopping at the first that fails. A restart waits until the node is back (`_back_from_restart`: its uptime started over, or its unique-ID on another node-ID) and has it registered again, as its ports may have changed. `publishes` listens on a telemetry queue, its subject watched for `on_demand.py`; `subscribes` reads the node's latest port list. `CANSession` stops a run when CAN disconnects |

### CLI flags

```
--can <iface>     CAN interface: a SocketCAN name (vcan0, slcan0, can0, ...), a python-can spec
                  (gs_usb:0, pcan:PCAN_USBBUS1, slcan:COM5@115200, ...), or the simulated bus (sim:classic,
                  sim:fd), which needs no bitrate. Required for direct mode.
--bitrate <n>     Bus speed in bit/s. Required with --can for non-SocketCAN adapters; no default. The session hands it
                  to every transport it opens (can_config.media_settings).
--data-bitrate <n>  CAN FD data-phase bitrate; opens a non-SocketCAN adapter as CAN FD (can_config.FD_INTERFACES;
                  slcan at its presets only, can_config.FD_DATA_BITRATES).
                  The session's transports then run MTU 64 at "<bitrate> <data-bitrate>". SocketCAN
                  ignores it: its MTU follows the interface (72 in sysfs means CAN FD).
--recompile       Force `nnvg` to regenerate Python from DSDL even if outputs exist.
--bind <host>     Host/IP to bind the HTTP server to (default 127.0.0.1; 0.0.0.0 exposes it on the network, which needs CYNITOR_AUTH_TOKEN or --insecure-no-auth).
--port <n>        TCP port to listen on (default 8080).
--data-dir <dir>  Folder for the databases (default: CYNITOR_DATA_DIR, else the per-user data folder; see data_dir.py).
--version         Print the version and exit.
--no-frontend     Serve only the REST API and WebSocket, not the dashboard.
```

Without `--can`, the backend starts in selection mode. Use `POST /api/can/connect` with `{"interface": "..."}` to attach.

By default the dashboard is served from the same port as the API, so a deployment is one binary. `--no-frontend` turns that off for API-only deployments, where something other than the browser dashboard is consuming the data. A checkout with no `website/` directory is API-only regardless. The startup banner says which mode is active.

### Tests

- `server/tests/` — backend unit tests (pytest); they mock the Cyphal stack. CI runs them on Linux (Python 3.10–3.12) and on Windows Server 2022 and 2025.
- `tests/integration/hub_session.py` — a whole CAN session through the CAN hub on a python-can `virtual` bus, with the real Cyphal stack and a simulated device and plug-and-play node; needs compiled DSDL. Then the simulated bus, its demo sensor, and a test node on it, named, decoded and changed as it runs. With `--fd` the device and Cynitor run Cyphal/CAN FD, and Cynitor's own frames on the wire must be CAN FD frames. CI runs both on Linux and both Windows images.
- `mcp_server/tests/` — the MCP adapter's tools (see [mcp_server/README.md](mcp_server/README.md)), Cynitor's API mocked. `tests/integration/mcp_walk.py` calls each of them on a running server and its simulated bus; CI runs it where it runs `hub_session.py`.
- `tests/integration/spec_walk.py` — takes a running server from idle to connected, decoding on demand, disconnected and replaying, and compares what it answers and streams with the specification of its protocol in [spec/](spec/README.md); CI runs it there too.
- `tests/e2e/` — Playwright checks of the static dashboard.
- `packaging/smoke-test.ps1` — checks the built Windows executable: bundled modules and libusb, a session through the hub, the dashboard and token, and that killing the PyInstaller bootloader stops the server.

### DSDL

DSDL definitions live in `dsdl_messages/`:

```
dsdl_messages/
  public_regulated_data_types/    git submodule — uavcan/, reg/
```

`startup_setup.prepare_runtime()` runs `nnvg` to compile DSDL → Python under `python_compiled_messages/` (gitignored). The compiled output is cached; `--recompile` forces regeneration.

## Frontend

All frontend code lives in `website/`. Plain HTML/CSS/JS. No build step. D3 for plots and force graph and Tabulator for data tables, both vendored in `website/vendor/` so the dashboard works without internet access. Concern-focused script files load in order:

| File | Role |
|------|------|
| `state.js` | Global `state` object, constants (`PLOT_COLORS`, `PLOT_TICK_MS`), basic helpers (`el`, `escapeHtml`, formatters), API helpers (`apiBase`, `requestJson`), settings load/save (debounced 250ms, flushed on `beforeunload`), `showToast`, and `askConfirm` and `askText`, the dashboard's own confirm and prompt dialog, which every question the dashboard asks goes through (the browser's own are not used) |
| `cache.js` | Telemetry cache and per-node accessors: `cacheEvent`, `getNodeRate`, `getNodeHealthValue`, `getNodeVisualState`, `pruneNodeCache`, `buildSubjectDetailData` |
| `plot.js` | Multi-panel D3 time-series plot, shared by the Nodes and Subjects plots and Compare: axis setup, line rendering, hover crosshair + tooltip, interactive three-zone legend (color picker, line style cycling, visibility, remove), zoom/pan, timeline markers, freehand drawing, animation loop, resize handling |
| `compare-view.js` | Independent multi-graph compare view: graph cards and their editing rows (`buildComparePanel`: series picker, derived series, thresholds), the multi-series overlay each graph draws (`_renderCompareOverlay`), derived series (delta, ratio, moving avg, min/max, rate), presets, export/import workspace, per-graph controls, status strip, crosshair sync across graphs, and `openPlotInCompare` behind the Nodes and Subjects plots' Compare button |
| `detail-panel.js` | Per-node detail panel: subject cards, tab rendering (publishers, subscribers, servers, clients, registers, history), plot integration, selection helpers |
| `nodes-table.js` | Tabulator init, formatters, row build (port arrays joined to strings to avoid spurious cell re-renders), favourite + ghost delete actions, ghost rows pinned to bottom |
| `services-panel.js` | Service interaction: schema fetch, request form rendering, send/repeat/copy, persistent call history from backend, view-isolated state (`forSubjects` parameter), offline fallback for stale schemas |
| `registers-panel.js` | Register read/write UI: renders register list, type validation, edit controls, offline caching |
| `history-panel.js` | Node lifecycle history: timeline rendering, event labels/badges, subject activity summary, time-range filtering |
| `sequences-view.js` | Sequences view: the node to run on, the saved sequences as cards, a form that adds or changes a step (it keeps its element while the view is drawn again), the latest run followed each second while the view shows, and a run looked up on the node first and confirmed in a dialog that marks the steps to be skipped. Steps can also be added by doing them: while `state.sequenceAdding` is set, `registers-panel.js` and `services-panel.js` hand each write, call and restart that succeeded on its node to `noteSequenceStep` / `noteSequenceCall`, and the strip above the node panel's tabs (`#sequenceAdding`) shows it |
| `subjects-panel.js` | Subject browser: Tabulator-based table of all subjects and services, inline service expansion with node selector, integrated persistent history. Uses a stash/unstash pattern to protect the inline service detail DOM node from Tabulator's virtual re-renders |
| `graph-view.js` | Network topology: D3 force-directed graph with three view modes (nodes only / node-centric / subject-centric), live link traffic, drag-to-pin with persistent positions, adjacency highlighting, info panel that follows the selected node, hide-system / hide-offline / per-node-or-subject hide with restore badge, inline device rename, gravity bias by metric |
| `dsdl-editor.js` | DSDL custom-type editor: new / edit / new-version form with live preview, fixed-port-ID check, unsaved-draft prompt, compile-state lock. Opened by `dsdl-view.js`, which lends it what it needs of the tab (`DsdlEditor.attach`) |
| `dsdl-view.js` | DSDL Inspector tab: namespace tree with bus-activity badges, field-level search, dependency navigation, compile, type delete; opens the custom-type editor (`dsdl-editor.js`) |
| `testnodes-view.js` | Test nodes tab: cards to start, stop, change and delete test nodes, with health and mode changed in place (`PUT`); the editor builds each publisher's form from its type's value schema (`/api/dsdl/value-schema/…`), every number a constant or a waveform; Start asks first on a real bus (a 409 with `confirm: "real_bus"`). Polls `/api/testnodes` every 2 s while open; the tab's dot follows `test_node` in `/api/nodes` |
| `record-view.js` | Record tab: subject/service/node pickers, per-recording cards with progress bars (with "no limit" rendering for unbounded recordings), live polling, edit-limits modal, duplicate, CSV/JSON export, Play-replay button on completed recordings |
| `replay-strip.js` | Replay playback strip above the main view: position scrub, speed selector, pause/resume/stop, MM:SS/MM:SS time display; polls `/api/replay/status` every 1 s; transitions to a "Finished" mode (Replay-again / Close) when the backend's `replay_ended` sentinel arrives with `finished: true` |
| `log-panel.js` | Right log panel: collapsible/resizable shell, ring buffer (the newest 1000 entries, all drawn, not persisted), Cyphal feed (diagnostic.Record + user-added text subjects), Server poller (`/api/logs?since=` every 2s, only what is new, with a line where records were missed), severity floor across sources, per-source toggle pills with count badges, each marked while nothing can come from its source (`logSourceProblem`, refreshed by `updateSemaphores` through `renderLogConnection`), an empty-state text per connection state, a count of unread warnings and errors on the shut panel's toggle, a count of new messages below when scrolled up, repeats folded into a count on the newest row, the listed messages saved to a file, text subjects held to half the list once it is full, the reader's place kept by the list itself (no browser scroll anchoring) |
| `connection.js` | WebSocket lifecycle, REST polling (status, nodes, interfaces), throughput meter, semaphores, `disconnectAll` shared teardown; forwards every event to `ingestLogEvent` for the log panel |
| `app.js` | Boot file: DOM event wiring (`bind`), settings restore, frontend-server heartbeat, sidebar view tab switching, the version under the sidebar with a pill to a newer release, announced once in a toast (`announceUpdate`) |

Top-level `const`/`let` declarations are shared globals across script tags (no modules). Cross-file references resolve at function-call time, not at load time, so script order matters: any dependent file must come after the one declaring its symbols.

### Data flow

```
Page load → loadSettings() → bind() → updateSemaphores()
            ↓ (auto-reconnect from saved state)
            connectDashboard() → openDashboard() → /api/status
                ↓ (no answer: retryDashboard() after 2, 4, 8, 16, then every 30 s)
            startStatusPolling() (5s) + startInterfacePolling() (3s while not yet on CAN)
                ↓
            User clicks CAN Connect (or another client did) → connectCan()
                ↓
            schedulePostCanStartup(5s) — wait for backend pipeline to come up
                ↓
            getAllNodes() (one-shot) + startNodesPolling() (1s)
            startThroughputTimer() (1s) + connectWs()
                ↓
            ws.onmessage → cacheEvent() → scheduleDetailRefresh() (100ms debounce)
                                        + scheduleTableRefresh() (1s debounce)
```

The frontend never blocks on a single source. WebSocket is for live events; REST is for structural snapshots and connection metadata.

Nine views share the same WebSocket and REST data:
- **Nodes view** — Tabulator table of nodes (with ghost rows, pinned to the bottom, for devices remembered from before that hold no node-ID now; Hide offline in its strip leaves every offline row out), detail panel below with tabs (Publishers, Subscribers, Servers, Clients, Registers, History).
- **Subjects view** — Tabulator table of all subjects and services across the network. Services can be expanded inline with a node selector and request form. Both views use `services-panel.js` for service interaction but maintain isolated state via the `forSubjects` parameter pattern.
- **Graph view** — D3 force-directed graph showing device nodes (circles) and subject nodes (diamonds) with directional pub/sub links and animated live-traffic indicators. Three view modes (nodes only / node-centric / subject-centric), drag-to-pin with persistent positions, zoom/pan, adjacency highlighting, hide-system / hide-offline / per-node-or-subject hide with a restore badge, inline device rename, gravity bias by total links / channels / rate / payload.
- **Compare view** — independent graphs for side-by-side multi-series comparison.
- **DSDL view** — namespace tree of loaded types with bus-activity badges, custom-type editor.
- **Record view** — capture filtered events into per-recording SQLite stores with limits.
- **Sequences view** — steps saved to run on a node in a row, to set it up and check it.
- **Test nodes view** — Cyphal nodes of the user's own on the bus, each with publishers of any compiled type.
- **Debug view** — the bus's health and transport diagnostics, and a raw CAN frame monitor (Trace, By ID).

Independent of the views, the **Right log panel** (toggled from the right edge) is a unified timeline of Cyphal diagnostic messages, user-picked text subjects, and the backend's `/api/logs` stream.

### State

The global `state` object holds everything mutable: connection flags, timer IDs, latest-payloads, subject history (per `subject_id:attr_name` key), selection IDs, per-subject hidden plot series (`Map<sid, Set<attr>>`), and UI prefs. Mutations are direct; rendering reads `state` synchronously.

Service interaction state is duplicated per view to prevent cross-contamination: `serviceCallState` / `_subjectServiceCallState`, `expandedServiceId` / `_subjectExpandedServiceId`, and `_subjectServiceNodeId`. Shared rendering functions in `services-panel.js` accept a `forSubjects` boolean to read/write the correct slot. Plot subject selection is similarly isolated: `_nodesPlotSubject` and `_subjectsPlotSubject` are saved/restored on view switch so closing a plot in one view doesn't affect the other. Detail panel height and collapsed state are stored per-view (`_nodesDetailHeight`/`_nodesDetailCollapsed`, `_subjectsDetailHeight`/`_subjectsDetailCollapsed`) and swapped on view switch.

`localStorage` persistence (key `cynitor.dashboard.settings.v1`, with `pycyphal.dashboard.settings.v2` read once as a legacy fallback for users upgrading from the pre-rename build) is debounced 250ms and flushed on `beforeunload`. Heavy or transient data (telemetry payloads, full table rows) is *not* persisted — only layout/preferences.

### Cache pruning

`pruneNodeCache()` runs after each `/api/nodes` response and drops entries from `state.latestByNode`, `state.latestBySubject`, `state.subjectHistory`, and `metricMaxLen` whose subject/node is no longer advertised by any node. Lag is bounded by the polling interval (1–60s).

### Plot

The detail panel's plot in `detail-panel.js#renderPlot` is a stack of one mini-panel per visible numeric attribute, each with its own y-axis scale. Panels share a single x-axis at the bottom and a single hover crosshair that spans the full stack. Series are joined by attribute name (`(d) => d.name`) so a panel persists across renders and only its line/axis updates. Each panel has its own clipPath keyed by `subject_id` + attribute name to keep lines confined when values spike.

The plot redraws every `PLOT_TICK_MS` (100ms) while data is live; otherwise the loop pauses until the next user interaction or new event. The tooltip re-evaluates on each render tick at the stored cursor pixel position, so values update in real time as data scrolls under a stationary cursor. Synced crosshairs (in compare view) store a timestamp instead, which is re-broadcast from the source plot each tick.

The legend uses three-zone `<div>` pills: left swatch (click to pick color via native `<input type="color">`), center label (click to toggle visibility), and optional style indicator (click to cycle through 9 line styles: 5 stroke-dasharray + 4 marker shapes) and remove button. Legend items for derived series, thresholds, and compare series carry all four zones. The legend's full DOM is only rebuilt when the underlying series set changes — within a stable set, only classes update. In Compare the legend is a table (`.plot-legend--table`): each row adds the series' unit and its last, lowest and highest value over the time in view (`_statsInView` in compare-view.js), in fixed-width columns that line up; the values are written into their cells on every draw, so the rows stay put.

### Compare view

`compare-view.js` provides independent graphs for side-by-side multi-series comparison. Each graph has its own series list, derived series, thresholds, timeline markers, freehand drawings, time window, and animation loop. Graphs are stored in `state.compareGraphs` and persisted in localStorage. A graph's card is a header (Edit, name, time controls, Save/Clone/Remove), its editing rows (`.compare-card-editor`: the series, derived and threshold rows of `buildComparePanel`, and the display row), folded away under Edit, and its body (`.compare-card-body`): the plot, and a column of controls at its side (`.compare-side`) that shows when the graph is collapsed (`collapsed`, kept with it). Collapsed, the header and editing rows are hidden, the legend is one line of names (CSS only), and the column holds the expand button, a time-window menu, and the pause and Sync buttons, which move there from the header and back. Collapse All / Expand All in the toolbar sets every card through `card._setCollapsed`; `_syncCollapseAll` keeps its label, as `_syncPauseAll` keeps Pause All's.

**Derived series** are computed from raw series at render time via `_computeDerived()`: delta (A−B), ratio (A/B), moving average (windowed), min/max envelope (rolling: at each sample, the lowest and highest of the last N samples, kept in a monotonic queue so it costs one pass), and rate of change (Δv/Δt). Each type declares its source count and optional window parameter (in samples). Add says what a derived series still needs (a series in the graph, Source A or B) and focuses that box, as a threshold's Add does for its value.

**Zoom/pan** is implemented in `bindPlotTooltip`: Ctrl+wheel zoom scales `cfg._zoom` centered on cursor (the wheel alone scrolls the page), drag translates `cfg._panOffset`. `computePlotScales` applies zoom and pan to the base X domain. With the graph's `clickPauses` on (off by default), a click toggles pause (with 250ms delay to distinguish from double-click); double-click resets zoom and pan.

**Timeline markers** (`cfg.markers[]`) are placed with Shift+click and rendered as vertical dashed lines with labels by `_renderMarkers`. Each marker has a timestamp, label, optional note, color, and line style. Clicking near an existing marker opens an inline edit form (`_openMarkerForm`) with save/delete. The graph's Markers row (`refreshMarks` in `buildComparePanel`) lists the markers by time and counts the drawings; `_syncMarks` refreshes it whenever either changes, and `_showMarker` pauses the graph with a marker in the middle of its window (`pausedAt` = the marker's time + 40% of the window).

**Freehand drawings** (`cfg.drawings[]`) are captured with Alt+drag. Points are stored as `{t, y}` (timestamp + normalized 0–1 panel height) so they scroll with the timeline. Drawings and markers are clipped to the plot, as its lines are, so once scrolled past the y-axis they are cut there rather than drawn over it. Drawing color, width, and dash style are configurable per-graph via toolbar controls. Alt+double-click clears all drawings.

**Sync**: graphs with `sync` on share their view. `_shareView(graph)` copies a synced graph's pause (`paused`, `pausedAt`, the resume glide), time window, zoom and pan to the other synced graphs and redraws them; it runs whenever one changes: from its header controls (the `invalidate` they call), from its plot (the restart `bindPlotTooltip` calls after a wheel zoom, drag, double-click or click-pause), from `_showMarker`, and after Pause All, so synced graphs hold one moment. A graph that turns Sync on takes the group's view. Each synced graph also draws the other synced graphs' markers (`_markersShown`, their hover note naming the graph that owns them, where they are edited); when one's markers change, `_syncMarks` redraws the group (`_redrawSynced`), paused graphs included. A synced graph whose next graph (in `state.compareGraphs`, the cards' order) is synced too draws its time axis without labels and with a bottom margin of `PLOT_MARGIN.top`, its plot taking the room (`timeLabels` in `_renderCompareGraphNow`, part of its fingerprint).

**Crosshair sync** uses custom DOM events (`crosshair-sync`, `crosshair-hide`) dispatched on the `.compare-cards` container. Each plot stores both `_cursorMx` (local pixel) and `_syncedT` (received timestamp) and re-evaluates on every render tick.

**Fingerprint-based re-rendering**: `_renderCompareGraphNow` computes a string fingerprint from all render-affecting state (series data, time window, zoom, pan, styles, markers, drawings). If the fingerprint matches the previous render, the function returns early. Any state change invalidates the fingerprint via `cfg._fingerprint = ''`. A render draws what the plot shows, not what the history holds: `_pointsToDraw()` keeps a line's points in view (and one beyond each edge), and of a pixel column holding more than two, only its lowest and highest, so no spike is lost. `_linePath()` writes a line in tenths of a pixel as whole numbers, and the path is scaled back by 0.1 (`vector-effect: non-scaling-stroke` keeps its stroke and dashes their size; the lines' group holds the clip): as text, a fraction costs several times a whole number, and that was most of a dense line's redraw. `plotData()` keeps a publisher's points, filtered once, while the field's history stays as it is. Together these halve a redraw of two graphs of six 100 Hz series on a 1920 px screen (10.2 to 5.1 ms, the picture unchanged). The animation timer skips graphs scrolled out of view (an `IntersectionObserver` tracks the cards); they catch up when they come back.

**Presets** save/load named graph configurations. **Export/Import** serializes the full workspace (all graphs + saved configs) as a JSON file. A preset, the workspace file, a clone and the persisted settings all hold a graph as `compareGraphConfig()` gives it, and read one back through `sanitizeCompareGraph()`, which keeps what is valid and fills in defaults.

## Telemetry event format

Every event flowing from `ScannerNode` through `TelemetryManager` to consumers uses this JSON shape:

```json
{
  "subject_id": 7509,
  "timestamp": "2026-03-13T10:30:45",
  "timestamp_unix": 1741949445.123,
  "rate": 1.0,
  "subject_rate": 5.0,
  "message_type": "Heartbeat_1_0",
  "publisher_node_id": 42,
  "attributes": [
    {"attribute": "uptime", "value": 12345, "unit": "microsecond"},
    {"attribute": "health", "value": "NOMINAL"}
  ]
}
```

`rate` is per publisher, keyed by `(subject_id, publisher_node_id)`; `subject_rate` sums all publishers of the subject. Node-level views sum `rate` (`getNodeRate`), subject-level views use `subject_rate` (`getSubjectRate`). `timestamp_unix` comes from the transfer's transport timestamp.

Consumers identify a series by `(subject_id, attribute)`. The frontend keeps a per-attribute time-series under `state.subjectHistory["{subject_id}:{attr_name}"]` capped at 3600 samples per key.

## Project structure

```
cynitor/
  server/
    main.py                 Entry point, lifecycle orchestration
    scanner_node.py         CAN network discovery and subscriptions
    scanner_registers.py    ... its register reads and writes
    scanner_services.py     ... its service clients and calls
    node_info.py            Per-node state tracking
    node_identity_map.py    Stable unique_id ↔ node_id mapping
    telemetry_manager.py    Event routing and caching
    websocket_server.py     REST + WebSocket server, serves the dashboard
    api_*.py                ... the REST API's handlers, a module a part of the API
    event_logger.py         SQLite event persistence
    allocator.py            Node-ID allocator, off unless asked for
    startup_setup.py        DSDL compilation, env setup
    log_store.py            In-memory log buffer for /api/logs
    dsdl_manager.py         DSDL discovery, namespace tree, custom-type CRUD
    replay.py               Recording replay engine (subscriber queues + timing)
    frame_capture.py        Raw CAN frame capture (transport-level tap)
    raw_log.py              Raw CAN logs to candump .log files
    cyphal_v11.py           Noticing Cyphal v1.1 traffic on the bus
    bus_errors.py           Errors on the bus, said once and shown while they last
    firmware.py             Firmware updates: file server for bootloaders
    type_guess.py           Guessing a subject's type from its payloads
    simulation.py           The simulated bus (sim:classic, sim:fd) and its devices
    demo_devices.py         The demo nodes, on the simulated bus or tools/demo_nodes.py
    testnodes.py            Test nodes: value schemas, waveforms, definitions, running them
    requirements.txt        Python runtime deps
    requirements-dev.txt    Adds pytest + pytest-asyncio for the test suite
    tests/                  pytest unit tests
  website/
    index.html              Layout
    state.js                Global state, settings, API helpers
    cache.js                Telemetry cache + per-node accessors
    plot.js                 Multi-panel D3 time-series plot
    compare-view.js         Multi-graph compare view
    detail-panel.js         Detail panel, tab rendering, subject cards
    nodes-table.js          Tabulator (nodes view) with ghost row support
    services-panel.js       Service interaction UI and persistent history
    registers-panel.js      Register read/write UI
    history-panel.js        Node lifecycle history timeline
    sequences-view.js       Sequences view: steps added, edited, run on a node and followed
    subjects-panel.js       Subject browser (subjects view) with inline service expansion
    graph-view.js           D3 force-directed network topology
    dsdl-editor.js          DSDL custom-type editor (opened by dsdl-view.js)
    dsdl-view.js            DSDL Inspector view
    record-view.js          Record tab: pickers, per-recording cards, export, replay launcher
    replay-strip.js         Replay playback strip: scrub, speed, pause/stop/finish-mode
    debug-view.js           Raw CAN frame debugging view (opt-in capture)
    testnodes-view.js       Test nodes tab: test node cards and the editor
    log-panel.js            Right log panel: Cyphal + Server feeds, picker, filters
    connection.js           WS + polling + lifecycle
    app.js                  Boot, bindings, heartbeat, view switching
    config.js               Empty placeholder; the backend serves its own
    vendor/                 D3 and Tabulator, copied unmodified from npm (see its README)
    styles.css              Fonts, theme tokens, the page
    <view>.css              The styling of each view (graph-view.css, log-panel.css, ...), linked in order by index.html
  dsdl_messages/
    public_regulated_data_types/   git submodule (uavcan/, reg/)
    custom/                        user-created DSDL types (gitignored content)
  packaging/
    build.sh                One-command build: binary, .deb, .AppImage
    cynitor-server.spec     PyInstaller spec (single-file binary)
    deb/                    control template, systemd unit, /etc/default file
    appimage/               AppRun, desktop entry, icon
  python_compiled_messages/ nnvg output (gitignored)
  tools/
    demo_nodes.py           The demo nodes (server/demo_devices.py) on a vcan of one's own
  README.md                 User-facing intro
  TECHNICAL.md              This file
  WEBSOCKET_README.md       API contract reference
```

## Extending

### Adding a new REST endpoint

1. Add a route in `server/websocket_server.py:_setup_routes`, and its handler in the `server/api_*.py` module of that part of the API.
2. Implement the handler. Use `self.session` for backend access.
3. Document it in `WEBSOCKET_README.md`.
4. (Optional) Wire it from the frontend in `connection.js`.

### Adding a new sidebar control

1. Add HTML in `website/index.html` under `.sidebar`.
2. Bind it in `website/app.js`'s `bind()` function.
3. If it's a setting that should persist, add it to `saveSettings`/`loadSettings` in `state.js`.

### Adding a new detail-panel tab

1. Add `<button class="detail-tab" data-tab="...">...</button>` in `index.html`.
2. Add the tab name to `validTabs` in `state.js#loadSettings`.
3. Handle the tab in `detail-panel.js#renderSelectedNodeContent`.

### Adding a new plot derivative

The plot in `detail-panel.js#renderPlot` operates on `state.subjectHistory["{subject_id}:{attr}"]` time series. Per-attribute panels are joined by attribute name; new attributes appear automatically once they arrive in cached events.

## Packaging

`packaging/` freezes the server into one self-contained executable. A
deployment is that file plus a browser: the binary serves the REST API, the
WebSocket stream and the dashboard from the same port.

`build.sh` produces three artifacts from one executable: the bare binary, a
`.deb` and an `.AppImage`. None of them open a window — the dashboard is
served to a browser, so there is nothing to display locally.

The `.deb` is the one that earns its keep: it puts the binary on `PATH`,
ships a systemd unit with an `/etc/default` file for options, and declares
`Conflicts`/`Replaces` against the old `cynitor` package so upgrading from the
windowed builds is clean. The `.AppImage` is a convenience wrapper; the
PyInstaller binary is already self-contained and needs only libc, so the
AppImage adds packaging rather than portability.

### Building

Tagged releases attach prebuilt artifacts, so building is only needed for
unreleased changes or another architecture.

```bash
pip install -r server/requirements.txt pyinstaller
python3 server/startup_setup.py --recompile   # generate compiled DSDL first
cd packaging && ./build.sh                    # binary + .deb + .AppImage
```

`./build.sh binary` stops after the executable, which is all a plain
copy-and-run deployment needs. The full run also needs `fakeroot` for the
package and downloads `appimagetool` on first use. Everything lands in
`packaging/out/`, with the bare executable at `packaging/dist/cynitor-server`.

On Windows there is no `.deb` or AppImage, only the executable. From the
repository root, in PowerShell:

```powershell
pip install -r server/requirements.txt pyinstaller
python server/startup_setup.py --recompile
cd packaging; python -m PyInstaller cynitor-server.spec --noconfirm
.\smoke-test.ps1          # optional: what CI checks on every build
```

The result is `packaging\dist\cynitor-server.exe`.

### The spec

`cynitor-server.spec` drives PyInstaller. Key concerns:

- **Hidden imports** — pycyphal and python-can use dynamic imports extensively. The spec enumerates every submodule our code touches.
- **Bundled data** — `python_compiled_messages/` (pre-compiled DSDL), `dsdl_messages/` (source definitions) and `website/` (the dashboard) are packed into the binary.
- **pydsdl's vendored parser** — pydsdl reaches `parsimonious` by prepending its own `third_party` directory to `sys.path`. That directory is not a package, so static analysis cannot follow the import; the spec ships the tree as data at the same relative path and aborts if pydsdl ever moves it.
- **Compiled DSDL is mandatory** — the spec aborts if `python_compiled_messages/` is absent: the frozen binary does not recompile the public regulated types. Run `python3 server/startup_setup.py --recompile` before building.
- **Custom types compile at run time** — through `pycyphal.dsdl.compile`, in-process. The spec therefore bundles nunavut's templates and language modules (`collect_data_files` / `collect_submodules`) and pydsdl's `grammar.parsimonious`.
- **Project root detection** — `startup_setup.resolve_project_root()` returns `sys._MEIPASS` when frozen. It is the only frozen-aware code: `prepare_runtime()` derives `sys.path`, `PYCYPHAL_PATH` and `CYPHAL_PATH` from it, and runs before anything imports the generated `uavcan.*` packages, so no PyInstaller runtime hook is needed.

### Versioning and releases

The version lives in exactly one place, `server/version.py`, and the binary
reports it with `--version`.

Between releases it carries a `.dev0` suffix (`1.4.0.dev0` after 1.3.0), so a
build from `dev` never reads as the release before it; the update check sorts
it just below its release. To cut a release, drop the suffix first, then tag
to match, and after the release set the next `.dev0`:

```bash
# edit server/version.py -> __version__ = "0.8.0"
git commit -am "Release 0.8.0" && git push
git tag v0.8.0 && git push origin v0.8.0
```

The tag triggers `build-server.yml`, which refuses to build when the tag and
the module disagree, so a `v0.8.0` tag cannot publish a binary named `0.7.0`.
The build is done on the oldest supported distribution on purpose: glibc is
forward compatible, so the artifact runs on newer systems but not the reverse.

Every release build runs the binary against a CAN interface that does not
exist. Direct-attach mode reaches the pycyphal, pydsdl and python-can imports
before it touches any device, so that exercises the whole chain and fails if
anything is missing from the bundle. Two releases shipped unusable before this
check existed, because the binary started and served the dashboard perfectly
and only failed on connect.

### Process lifetime

The frozen binary is a bootloader parent with the interpreter as its child. A
`SIGKILL` to the bootloader cannot be forwarded, so `main.py` arms
`PR_SET_PDEATHSIG` at startup to be signalled when its parent dies; otherwise
the server can outlive whatever started it and keep holding port 8080.
`SIGTERM` is routed into the existing interrupt path so the CAN session and
HTTP server shut down in order.

The orphan guard compares against the parent recorded at startup rather than
against pid 1, because an orphan is reparented to the nearest subreaper, which
is only init when no other one is registered.

## Testing

Backend unit tests live in `server/tests/`:

```bash
cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/ -v -p pytest_asyncio.plugin
```

`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` prevents ROS2 plugin conflicts in some environments. Required: `pip install pytest pytest-asyncio aiohttp`, or `pip install -r server/requirements-dev.txt`, which adds the test runner to the runtime requirements.

Frontend e2e tests live in `tests/e2e/` and serve `website/` themselves (or reuse a server already on port 5500):

```bash
pip install -r tests/e2e/requirements.txt && playwright install chromium
cd tests/e2e && python3 test_landing_page.py
```

## Conventions

- `rem` units only (no pixels) in CSS.
- `aria-label` on every icon-only button.
- Sanitize all dynamic HTML with `escapeHtml()` before insertion.
- Mutations go through the global `state` object; no per-component state.
- No new external dependencies beyond D3 and Tabulator (both vendored in `website/vendor/`, no CDN).
- All `.md` files in this repo are written in English.

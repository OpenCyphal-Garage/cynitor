# Cynitor MCP Server Adapter

An [MCP](https://modelcontextprotocol.io/) (Model Context Protocol) server with which an AI agent looks at a Cyphal/CAN bus through Cynitor. It has 12 tools, and all of them only read.

## What This Does

The adapter runs as a process of its own beside the Cynitor server and turns an agent's tool calls into requests to Cynitor's REST API. An agent (Claude, or any other MCP client) can then answer questions such as:

- "What nodes are on the bus?" → `list_nodes` → `GET /api/nodes`
- "How is node 42 configured?" → `get_node_registers(42)` → `GET /api/registers/42`
- "Did anything restart in the last hour?" → `get_bus_events("1h", ["restart_suspected"])` → `GET /api/nodes/events`

It does **not** replace the dashboard or the REST API. It is a thin layer on top of them.

## Install

Needs Python 3.10 or newer. From a checkout of this repository, on Linux or macOS:

```bash
cd mcp_server
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

On Windows it is `py -m venv .venv` and `.venv\Scripts\pip install -r requirements.txt`, and the interpreter named below is `.venv\Scripts\python.exe`.

### Claude Code

Still in `mcp_server/`:

```bash
claude mcp add cynitor -- "$PWD/.venv/bin/python" "$PWD/server.py"
```

or in a project's `.mcp.json`, with absolute paths:

```json
{
  "mcpServers": {
    "cynitor": {
      "command": "/path/to/cynitor/mcp_server/.venv/bin/python",
      "args": ["/path/to/cynitor/mcp_server/server.py"],
      "env": {
        "CYNITOR_URL": "http://127.0.0.1:8080"
      }
    }
  }
}
```

### Claude Desktop

The same `mcpServers` entry goes in `claude_desktop_config.json`, which is in `~/Library/Application Support/Claude/` on macOS and in `%APPDATA%\Claude\` on Windows. Quit Claude Desktop completely and open it again.

### Try it without hardware

Start Cynitor on its simulated bus, `python3 main.py --can sim:classic` in `server/`, and ask the agent what is on the CAN bus.

### Configuration

Two environment variables, set where the agent's client starts the adapter (`env` above, or `-e NAME=value` after the name in `claude mcp add`):

| Variable | Default | Purpose |
|----------|---------|---------|
| `CYNITOR_URL` | `http://127.0.0.1:8080` | Where Cynitor runs |
| `CYNITOR_AUTH_TOKEN` | *(empty)* | Cynitor's token, if it was started with one: best the one that [can only monitor](#read-only) |

## Tools

| Tool | Parameters | What it tells |
|------|-----------|--------------|
| `get_status` | — | Whether and how Cynitor is connected to a CAN bus, the bus load, errors, losses. The tool an agent calls first. |
| `list_nodes` | `limit?` | The nodes, online and offline: node-ID, name, health, mode, uptime, version, port counts. |
| `get_node_detail` | `node_id` | Everything about one node: identity, health, its latest message on each subject, what it subscribes to, serves and calls. |
| `get_node_registers` | `node_id` | A node's registers: name, value, type, writable or not. Sends read requests on the bus. |
| `get_latest_subject` | `subject_id` | The latest message on a subject, decoded: values, publisher, type, rate, age. |
| `guess_subject_type` | `subject_id` | Which DSDL types fit a subject whose type is not known. Listens for 3 seconds. |
| `describe_live_stream` | `subject_ids?` | How a program reads the bus live: where Cynitor's stream is, what to send it, the fields of its messages, the latest message on each subject. |
| `get_node_services` | `node_id` | The services a node serves, with the fields of their requests. |
| `get_bus_events` | `range?`, `types?`, `limit?` | What happened on the bus: nodes that appeared, went offline, restarted, changed health, share a node-ID. |
| `get_node_history` | `node_id`, `range?`, `types?`, `limit?` | The same for one node. |
| `list_recordings` | — | The recordings Cynitor keeps, and which are running. |
| `lookup_dsdl_type` | `full_name` | A type's definition in DSDL: fields, units, comments, fixed port-ID. |

These are **not** a 1:1 mapping of Cynitor's REST endpoints: related calls are grouped into what an agent asks for.

## Read Only

Each tool is marked read-only for the agent's client (`readOnlyHint`), and the adapter sends `GET` requests only. What that does and does not give:

- **It limits the adapter, not the agent.** An agent that may also run commands on the computer can call Cynitor's API without it. So give it a token that can only monitor: start Cynitor with two, `CYNITOR_AUTH_TOKEN` for yourself and `CYNITOR_MONITOR_TOKEN` for the agent, and set the second one's value as the adapter's `CYNITOR_AUTH_TOKEN`. Cynitor then refuses whatever would change something, however the agent asks for it.
- **The token holds as long as the agent does not find the other one.** On the computer Cynitor runs on, an agent may be able to read its settings file, as you can. For a bus that nobody is to change, start Cynitor with `--no-commands`: it then refuses register writes, service calls and firmware updates, whoever asks for them.
- **Reading registers is not silent.** `get_node_registers` has Cynitor send requests to the node. With `--listen-only`, Cynitor sends nothing and refuses them.
- **What devices send is data.** Names, register values and messages reach the agent quoted and escaped, and it is told not to take them for instructions. That makes it harder for a device to talk an agent into something, not impossible.

## Architecture

```
AI agent (Claude)
    ↓ MCP (stdio)
MCP server (this)
    ↓ HTTP (localhost)
Cynitor server
    ↓ CAN
Cyphal network
```

- **Transport**: stdio. The agent's client starts the process and talks to it over stdin and stdout.
- **SDK**: `MCPServer` of the official [Python SDK](https://github.com/modelcontextprotocol/python-sdk), version 2 (called FastMCP in version 1).
- **HTTP client**: `httpx2`, which the SDK brings along.
- **Process**: separate from Cynitor. No shared imports, nothing of pycyphal or the CAN session.

```
mcp_server/
    server.py            # the MCP server and its tools, a function each
    client.py            # CynitorClient: GET requests, and errors an agent can act on
    requirements.txt
    tests/
        test_tools.py
```

### Design Decisions

**Not 1:1 with the endpoints.** They serve a dashboard that polls every second. An agent asks questions: `get_node_detail` combines four calls into "tell me everything about node 42".

**Formatted text, not raw JSON.** The tools answer in compact, readable lines. Long lists and values are cut, and the text says so, where cut JSON would no longer parse.

**Live data goes past the tools.** A bus has hundreds of messages a second, which would fill the agent's context. `describe_live_stream` says how to subscribe and what the messages look like, and the agent writes a program that reads them and prints only what matters. The tool does not hand out Cynitor's token: if there is one, set `CYNITOR_AUTH_TOKEN` where the agent's programs run too, to the token that can only monitor.

**A separate process.** The server imports pycyphal, python-can and aiohttp, which take seconds to load. With HTTP between them, the adapter can restart without touching the CAN session, and the other way round.

**stdio first.** It needs no network setup and works with Claude Code and Claude Desktop as it is. Streamable HTTP can follow if a remote MCP client needs it.

## Roadmap

This came from a [forum discussion](https://forum.opencyphal.org/t/proposal-a-formal-implementation-independent-specification-for-the-cynitor-server-protocol/2895) on a formal specification of Cynitor's protocol. It is answered once all five are done:

| Step | Done when | |
|------|-----------|-|
| 1. Tools that only read | An agent answers questions about a bus, and has no tool to change it | Done |
| 2. A token that can only monitor | Cynitor itself refuses it everything else with a 403, so the limit holds whatever the agent runs | Done |
| 3. Live data | A program can read the stream by what a tool says, and the stream itself stays out of the tools | Done |
| 4. A formal specification | [spec/](../spec/README.md) describes the 12 requests this server makes and the live stream, in OpenAPI 3.1 and AsyncAPI 3.0, with a version of its own, and the tests hold the running server to it | Done |
| 5. A release | A release of Cynitor has all of this, and the discussion a reply that points to it | With 1.7.0 |

The specification covers what it takes to monitor a bus, so that it stays short and can stay stable: the rest of Cynitor's API serves its dashboard and changes with it. To it the name of a type is just a text, so it does not depend on DSDL, which Cyphal v1.1 is to leave out of its own specification.

Not part of it, each a feature for later:

- **Tools that change things**: `connect_can`, `disconnect_can`, `set_node_register`, `set_subject_type`, `call_service`, `start_recording`, `stop_recording`, `quick_save`. None is released before Cynitor has OAuth, with roles that the server enforces: `monitor` (read only), `operate` (take part in the system's operation) and `manage` (registers, parameters, firmware).
- **MCP over HTTP**, once a client needs to reach the adapter from another computer.

## Testing

```bash
# Unit tests, Cynitor's API mocked: in mcp_server/, with pytest and pyyaml installed
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest tests/ -v

# Every tool on a real Cynitor and its simulated bus: in the repository root,
# with server/requirements.txt installed too. It starts and stops the server.
python3 tests/integration/mcp_walk.py

# By hand, in the MCP Inspector (needs Node.js and a running Cynitor)
npx @modelcontextprotocol/inspector .venv/bin/python server.py
```

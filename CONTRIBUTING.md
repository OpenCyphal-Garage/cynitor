# Contributing

Changes go to the `dev` branch; `main` takes them by pull request, and a tag on
`main` makes a release once every test suite passes.

Before sending a change, run the tests it touches.

Backend, from `server/`:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest tests/ -v -p pytest_asyncio.plugin
```

Add `-p pytest_cov --cov=. --cov-report=term` to see which lines the tests
reach; CI puts the same table on the Python 3.12 Linux job's summary.

MCP adapter, from `mcp_server/` (needs `pip install -r requirements.txt pytest pyyaml`):

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest tests/ -v
```

Lint and types, as CI checks them (`pip install ruff==0.6.9 mypy==1.13.0`):

```bash
ruff check server tools tests mcp_server   # from the repository root
(cd server && mypy .)                      # settings in server/mypy.ini
```

Integration, a real Cyphal stack behind the CAN hub on a virtual bus, a running
server's API walked over HTTP, and the MCP adapter's tools and the specification
in `spec/` tried on one (both need `mcp_server/requirements.txt` too), from the
repository root:

```bash
python3 tests/integration/hub_session.py
python3 tests/integration/hub_session.py --fd
python3 tests/integration/api_walk.py
python3 tests/integration/mcp_walk.py
python3 tests/integration/spec_walk.py
```

or all five under pytest, each reported on its own: `pytest tests/integration`.

Dashboard, end to end in Chromium (needs `pip install playwright` and
`playwright install chromium`), from `tests/e2e/`:

```bash
python3 test_landing_page.py
```

A change to the REST API or the WebSocket messages updates `WEBSOCKET_README.md`
too. What `spec/` describes is a promise to other programs: a change to it updates
the documents there and raises the version of the protocol, as
[spec/README.md](spec/README.md) says. Security problems are reported privately: see [SECURITY.md](SECURITY.md).

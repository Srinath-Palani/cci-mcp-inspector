# MCP Server Inspector

A standalone tool that connects to MCP (Model Context Protocol) servers and produces
a complete, evidence-backed profile of each one: protocol version negotiation,
authentication requirements, capabilities (tools / resources / prompts), transport
status, and a structured attribute report — via a CLI **and** a web UI.

Every field in a report traces to a live server response or declared config.
Nothing is inferred from the server name or guessed.

## Features

- **Live protocol handshake** — negotiate-latest-first across MCP spec versions
  (`2024-11-05` … `2026-07-28`), with the negotiation walk recorded.
- **Auth discovery** — detects OAuth 2.1 (authorization-code & client-credentials),
  Bearer token, Personal Access Token, and API key; full browser OAuth flow supported.
- **Capability discovery** — paginated `tools/list`, `resources/list`, `prompts/list`,
  with Read/Write/Delete classification from declared annotations only
  (blank-when-unconfirmed, never a name-keyword guess).
- **Transport status** — flags servers still on the deprecated HTTP/SSE (`/sse`)
  transport vs current Streamable HTTP (`/mcp`), and detects `410 Gone` retired endpoints.
- **Attribute report** — Distribution Type, Protocol Version, Pricing, Hosting,
  Authentication, TLS, Transport, Tools Operations, Deployment, plus a
  **Server Info** section (name, endpoint URL, GitHub repo, and a real resolved
  traffic name — proxy → `server.json` → MCP registry → live handshake).
- **Batch inspection** — inspect many servers at bounded concurrency with a merged
  protocol/capabilities CSV.
- **Reports in every format** — JSON, CSV, Markdown, HTML, console.

## Layout

```
MCP_Server_Inspector/
├── src/                     # inspection engine (CLI + shared)
│   ├── agents/              # discovery, analysis, attribute extraction
│   ├── graph/               # LangGraph pipeline + report builder
│   ├── models/              # pydantic structured-output models
│   ├── utility/             # connection, auth, traffic-name, report generators
│   └── workflows/           # CLI entry point
├── api_bridge/              # FastAPI backend the web UI talks to
├── custom-inspector/        # web UI (React + Vite)
├── examples/                # example server configs
├── tests/                   # test suite
├── requirements.txt
└── mcp.json
```

## Quick start

### 1. Clone & install

The repo root **is** the inspector — there is no nested `MCP_Server_Inspector/`
folder. Clone, then create the virtualenv at the repo root (it is gitignored, so
everyone creates their own):

```bash
git clone https://github.com/Srinath-Palani/cci-mcp-inspector.git
cd cci-mcp-inspector                 # repo root — NOT custom-inspector

python3.13 -m venv .venv             # create the venv HERE (repo root)
source .venv/bin/activate            # prompt shows (.venv)
pip install -r requirements.txt
```

Create a `.env` for the LLM analysis step and put **your own** Fireworks API key in it
(get one at https://fireworks.ai/account/api-keys). `.env` is gitignored — never commit it.

```bash
cp .env.template .env
# then edit .env:
FIREWORKS_API_KEY=fw_<your-fireworks-key>
```

All LLM calls go to Fireworks; the endpoint is fixed in code and OpenAI keys are never used.

> **Run backend commands from the repo root, not from `custom-inspector/`.**
> `custom-inspector/` is the React frontend — it has no Python venv and no
> `main.py`. The venv and `api_bridge/main.py` both live at the repo root.
>
> ```bash
> # WRONG                       # RIGHT
> cd custom-inspector           cd cci-mcp-inspector
> source .venv/bin/activate     source .venv/bin/activate
> python api_bridge/main.py     python api_bridge/main.py
> ```

### 2. Configure a server

Edit `examples/example_servers.json` (or pass your own `--config`):

```json
{
  "name": "Notion",
  "connection_type": "http",
  "endpoint_url": "https://mcp.notion.com/mcp",
  "skip": 0
}
```

A GitHub-hosted stdio server uses `command`/`args` and an optional `repository`
(recorded in the report's Server Info section).

### 3a. CLI

```bash
# one server
python -m src.workflows.mcp_inspector_workflow --server notion

# all configured servers
python -m src.workflows.mcp_inspector_workflow --all

# custom config + output dir
python -m src.workflows.mcp_inspector_workflow --config mcp_config/mcp_client.json --all --output-dir ./batch_results
```

### 3b. Web UI

Two processes, two folders — backend (Python) from the repo root, frontend (React)
from `custom-inspector/`:

```bash
# Terminal 1 — backend (FastAPI, binds 127.0.0.1:8000). Run from the REPO ROOT:
cd cci-mcp-inspector
source .venv/bin/activate
python api_bridge/main.py

# Terminal 2 — frontend (React dev server). Run from custom-inspector/:
cd cci-mcp-inspector/custom-inspector
pnpm install
pnpm dev
```

The UI lets you add endpoints, auto-detect auth (Connect), run OAuth in a popup,
inspect one or many servers, and download each report format. The frontend calls
the backend at `http://localhost:8000`, so start the backend first.

## Output files

Each inspection writes to `reports/<server>_<timestamp>/`:

| File | Contents |
|---|---|
| `inspection_report.json` | full merged report (capabilities, tools, attributes, metadata) |
| `discovery_raw.json` | raw discovery result, incl. `endpoint_url` / `repository` / `transport_info` |
| `analysis_raw.json` | raw LLM analysis result |
| `attribute_checklist.md` / `.csv` | attribute checklist (Server Info, Distribution Type, …) |
| `attributes.csv` | full attribute rows |
| `attribute_report.html` | rendered HTML report |
| `mcp_capabilities.csv` | per-tool capability rows |

Multi-server runs also write `all_servers_protocol.csv` (protocol + transport per
server) and `all_servers_capabilities.csv`.

## Tests

Run from the project root:

```bash
python tests/test_installation.py     # smoke-test the install
python tests/test_spec_alignment.py   # report-format / classification checks
```

(The suite includes API regression, transport-fallback, batch-concurrency, and
end-to-end tests; several hit live endpoints.)

## Notes

- The web UI requires the `api_bridge` backend — it holds the secrets, spawns stdio
  servers, and bypasses browser CORS, none of which a browser can do alone.
- Real credentials live only in `.env` (gitignored). `examples/` and
  `.env.template` contain placeholders only.

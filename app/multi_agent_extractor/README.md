# App 3 — Multi-Agent Invoice System (A2A + MCP)

Summarizes every invoice in a Box folder into a **per-client report**: invoice
count, total spend per currency, products purchased, and an invoice-by-invoice
breakdown. Files the system couldn't read are listed rather than dropped.

The work is split across three agents that talk over the **A2A protocol**, with
Box access through a **Box MCP server** and field parsing by **Gemini**. A web
UI and a CLI sit in front.

```
 Browser ──► UI server :8080 ──A2A──► Orchestrator :8000 ──A2A──► Files Agent :8001 ──MCP──► Box
 CLI ────────────────────────A2A──┘          │                                          ▲
                                             └──────A2A──► Extraction Agent :8002 ─MCP──┘
                                                                  │
                                                                  └──► Gemini (structured output)
```

| Component | Job |
|---|---|
| **Orchestrator** | Accepts `{"folder_id": "123"}` or free text ("summarize folder 123"). Asks the Files Agent for the file list, sends each file to the Extraction Agent (in parallel, bounded), aggregates per-client reports, streams progress. |
| **Files Agent** | Lists invoice files in a folder via Box MCP; filters by extension, skips folders and links. |
| **Extraction Agent** | Gets one file's text via Box MCP and parses invoice fields with Gemini structured output. Returns a per-file status (`ok` / `empty` / `error`). |
| **UI server** | Web page for requesting reports. Calls the orchestrator server-side and relays progress to the browser. |

### Design choices

- **Deterministic orchestration.** The pipeline is code, not LLM-routed
  delegation: every file is processed exactly once, a failure on one file is
  reported for that file without aborting the run, and cost scales with files
  rather than with LLM turns. The LLM is used where it adds value: parsing
  invoice text, and finding a folder ID in a free-text request.
- **Typed A2A contracts.** Agents exchange JSON *data parts*, validated with
  Pydantic on both sides (`models.py`). Any A2A client can call the agents; each
  publishes an agent card at `/.well-known/agent-card.json`.
- **Money is `Decimal`**, totals are kept **per currency** (never summed across
  currencies), and client names are grouped case- and punctuation-insensitively
  ("ACME Corp" and "Acme Corp" are one client).
- **Data-quality warnings** (missing client, line items exceeding the total,
  truncated text) travel with each invoice and show in the UI and text report.

## Quick start (no credentials)

```bash
pip install -e "app/multi_agent_extractor[dev]"
invoice-agents demo
# open http://127.0.0.1:8080 and request folder 1001 (1002 is empty)
```

The demo runs all four servers in one process with real A2A traffic between
them. Box is replaced by an in-process MCP server with sample invoices, and
Gemini by a rule-based parser.

## Running for real

```bash
cp app/multi_agent_extractor/.env.example .env   # fill in GOOGLE_API_KEY, BOX_*, A2A_API_KEY
invoice-agents box-tools                          # check the configured Box MCP tool names exist

invoice-agents serve files          # :8001
invoice-agents serve extraction     # :8002
invoice-agents serve orchestrator   # :8000
invoice-agents serve ui             # :8080 -> open in a browser

invoice-agents run --folder-id 123456789          # or from the terminal
invoice-agents run --text "summarize folder 123456789" --json
```

With Docker (one image, role chosen by command; only the UI port is published):

```bash
cd app/multi_agent_extractor
cp .env.example .env
docker compose up --build
```

In containers, prefer `BOX_MCP_TRANSPORT=http`. For stdio, extend the image to
install your Box MCP server binary.

## Configuration

All settings are environment variables (or `.env`); see
[`.env.example`](.env.example) for the full list. The important ones:

| Variable | Default | Notes |
|---|---|---|
| `GOOGLE_API_KEY` | — | Gemini key. Without it, google-genai falls back to Vertex AI env config. |
| `INVOICE_LLM_MODEL` | `gemini-2.5-flash` | |
| `BOX_DEVELOPER_TOKEN` | — | Passed to the Box MCP server (stdio env, or bearer header for http). |
| `BOX_MCP_TRANSPORT` | `stdio` | `stdio` (spawn `BOX_MCP_COMMAND`) or `http` (`BOX_MCP_URL`). |
| `BOX_MCP_LIST_TOOL` / `BOX_MCP_TEXT_TOOL` | `list_folder` / `extract_text` | Must match your server; checked at startup. |
| `A2A_API_KEY` | unset | Shared secret for agent-to-agent calls. Set it anywhere beyond localhost. |
| `UI_BASIC_AUTH` | unset | `user:password` for the UI. Otherwise put the UI behind your SSO proxy. |
| `MAX_CONCURRENCY` | `4` | Parallel extractions per folder run. |
| `MAX_FILES` | `500` | Larger folders are truncated (the report says so). |
| `PIPELINE_TIMEOUT_S` | `1800` | Hard limit for one folder run. |
| `LOG_FORMAT` | `json` | `json` for servers; `text` for local reading. |

## Operations

- **Health:** `GET /healthz` (process up) and `GET /readyz` on every agent.
  Files and Extraction are ready once the Box MCP session is open and the
  configured tools exist. The Orchestrator is ready when both downstream agents
  are healthy.
- **Fail fast:** a wrong tool name, missing Gemini credentials, or an unreachable
  Box MCP server stops the agent at startup, before it reports ready.
- **Resilience:** one long-lived MCP session per agent, with reconnect and retry
  on transport errors. Gemini HTTP errors are retried by the SDK, and malformed
  model output is retried once. A2A calls retry on connection errors.
- **Logs:** one JSON object per line with `task_id`, `folder_id` and `file_id`
  attached, so one invoice can be traced across all three agents.
- **Security:** inter-agent bearer auth (`A2A_API_KEY`). The UI sets a strict CSP
  with no inline scripts, renders invoice data as text only, guards CSV exports
  against formula injection, and caps concurrent runs (`UI_MAX_CONCURRENT_RUNS`).
  Containers run as non-root with a read-only filesystem.
- **State:** task state is in memory. Run one replica per agent, or plug in the
  a2a-sdk `DatabaseTaskStore` before scaling horizontally.

## Development

```bash
pip install -e "app/multi_agent_extractor[dev]"
cd app/multi_agent_extractor
pytest --cov          # 85% coverage gate; spins up all agents + UI in-process
ruff check . && ruff format --check .
mypy                  # strict
```

```
src/invoice_agents/
├── cli.py            # `invoice-agents` entry point
├── config.py         # typed settings (env / .env)
├── models.py         # Invoice, ClientReport, FolderReport, aggregation
├── box_mcp.py        # persistent Box MCP client
├── llm.py            # Gemini structured-output extractor
├── protocol.py       # A2A app factory, auth, executor base, RemoteAgent client
├── agents/           # files.py, extraction.py, orchestrator.py
├── server.py         # per-role ASGI app factories
├── client.py         # orchestrator client (CLI, UI, evals)
├── ui.py + static/   # web UI
├── demo.py           # offline demo: fake Box + rule-based parser
└── observability.py  # JSON logs with correlation ids
```

`requirements.lock` pins the exact versions the tests passed against and is
used by the Docker build. Regenerate it with `make ma-lock` after changing
dependencies in `pyproject.toml`.

## Evaluation

See [`evals/`](../../evals/README.md):

```bash
python evals/run_multi_agent_eval.py --mode mock                      # offline
python evals/run_multi_agent_eval.py --mode component                 # Box + Gemini, no servers
python evals/run_multi_agent_eval.py --mode e2e --folder-id <id>      # deployed system over A2A
```

In e2e mode, the delegation-order check uses the orchestrator's real progress
events.

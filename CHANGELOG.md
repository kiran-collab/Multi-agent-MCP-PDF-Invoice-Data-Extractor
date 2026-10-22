# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres
to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- `multi_agent_extractor` rebuilt as the installable `invoice-agents` package
  (v1.0.0) on current SDKs (a2a-sdk 1.x, mcp 2.x, google-genai 2.x); the
  prototype's placeholder ADK imports and the removed `A2AClient` API are gone.
- Orchestration is now a deterministic pipeline (every file processed exactly
  once, bounded concurrency, per-file failure reporting) instead of LLM-routed
  delegation. Agents exchange typed JSON data parts.
- Money uses `Decimal`; totals are kept per currency; client names are grouped
  case- and punctuation-insensitively.
- `evals/run_multi_agent_eval.py` targets the new package; e2e delegation checks
  now use the orchestrator's real progress events.

### Added
- Web UI for requesting folder reports with live progress, CSV/JSON export and
  data-quality warnings (`invoice-agents serve ui`).
- `invoice-agents` CLI (`serve`, `run`, `box-tools`, `demo`) and an offline demo
  that runs the whole system with fake Box data.
- Persistent Box MCP session with reconnect/retry, startup tool verification,
  and configurable tool names; Gemini structured-output extraction with
  prompt-injection guarding; inter-agent bearer auth; health/readiness probes;
  JSON logs with correlation ids.
- Dockerfile, docker-compose stack, `.env.example`, and a pinned
  `requirements.lock`.
- 82 tests that run all three agents and the UI in-process (coverage gate 85%);
  strict mypy; new CI job across Python 3.10–3.13.

### Fixed
- Box folder listings returned as one JSON block per item were parsed as an
  empty folder; unparseable listings now raise instead of returning no files.
- Mixed-currency invoices for one client were summed under a single currency.
- CI quality gates (GitHub Actions): ruff lint + format check, mypy on the
  `evals/` core, and pytest with a coverage gate across Python 3.10–3.13.
- Security & supply chain: Dependabot, `pip-audit`, Bandit, and CodeQL workflows;
  `requirements.in` + `make lock` flow for a hashed lockfile.
- Dev ergonomics: `pre-commit` config (ruff, mypy, secrets detection), `.editorconfig`,
  `Makefile`, and `noxfile.py`.
- Governance & docs: `LICENSE` (MIT), `SECURITY.md`, `CONTRIBUTING.md`,
  `CODEOWNERS`, this `CHANGELOG.md`, and issue/PR templates.
- `pyproject.toml` with ruff, mypy, pytest, coverage, and Bandit configuration.

## [0.1.0] — 2026-06-20

### Added
- Three invoice extractors under `app/`: `local_extractor`, `mcp_extractor`, and
  `multi_agent_extractor` (A2A + MCP).
- Evaluation harness under `evals/` with scorers, pydantic schema validation,
  tracing, runners, and reporting.
- Architecture diagrams for all apps and the evaluation pipeline.

# CFR Compliance MCP

[![CI](https://github.com/vvXranjan/cfr-compliance-mcp-v2/actions/workflows/ci.yml/badge.svg)](https://github.com/vvXranjan/cfr-compliance-mcp-v2/actions/workflows/ci.yml)

> An agentic compliance analysis system that evaluates contract clauses against
> authoritative U.S. federal regulations using MCP-based retrieval, deterministic
> rules, LLM reasoning, evidence verification, durable memory, human review
> workflows, and PostgreSQL-backed persistence.

**[Explore the results](https://vvxranjan.github.io/cfr-compliance-mcp-v2/)**: every
case, verdict and quote from the evaluation, with each quote checked against the
regulation text. Built from the committed result files, nothing typed by hand.

---

## Why This Project

LLMs are powerful, but they should not be allowed to freely invent regulatory
evidence or autonomously execute high-stakes decisions.

This system demonstrates a **controlled AI architecture** where:

- **authoritative regulatory retrieval comes first** — current CFR text is the
  only source of regulatory truth
- **deterministic checks are advisory** — LLM-free rules record review
  signals but do not decide; the labeled eval showed that letting them decide
  produced wrong verdicts, so they now inform reviewers instead
- **LLM reasoning is evidence-grounded** — the model must cite only the provided
  regulation, and provenance is attached by the retrieval layer, never the model
- **verification gates uncertain outputs** — conflicts and ungrounded results
  resolve to `NEEDS_REVIEW`, never silent acceptance
- **historical memory is advisory** — prior outcomes are context, not law, and
  can never override the current regulation
- **humans control unresolved decisions** — an explicit review lifecycle
  preserves the original automated result and an immutable audit trail
- **persistence and audit trails make every decision inspectable** — via
  filesystem or optional PostgreSQL, with a review dashboard

## Key Capabilities

- MCP-based retrieval of the official **eCFR** API (8 typed tools)
- Configurable **LLM evaluation** via an OpenAI-compatible endpoint
- Deterministic rule signals (LLM-free, advisory; legacy decisive mode kept for comparison)
- Evidence grounding + independent **verification**
- **Prompt-injection defenses** and security boundaries
- **Advisory compliance memory** with durable JSONL storage
- Immutable analysis snapshots
- **Optional PostgreSQL** backend with versioned SQL migrations
- Queryable **analysis history**
- **Human-in-the-loop review** with optimistic concurrency
- **Immutable audit events**
- Server-rendered **Jinja2 dashboard**
- **Docker + Docker Compose** deployment
- Liveness and readiness endpoints
- Labeled **evaluation harness**: 35 human-verified cases, 4 systems compared
- Offline, property-based, fuzzing, PostgreSQL and live LLM test suites

## Architecture

```mermaid
flowchart TD
    C[Contract / Clause] --> S[Security Boundary]
    S --> R[Authoritative eCFR Retrieval]
    R --> M[Memory Lookup<br/>Advisory only]
    M --> D[Deterministic Signals<br/>Advisory only]
    D --> L[LLM Evaluation]
    L --> V[Verification]
    V -->|uncertain| NR[NEEDS_REVIEW]
    V -->|verified| OK[VERIFIED]
    NR --> HR[Human Review]
    OK --> P[Persistence]
    HR --> P
    P -->|File| F[FileRepository - JSON reports]
    P -->|Optional PostgreSQL| PG[PostgresRepository - history + review]
```

Compliance Memory is drawn below retrieval on purpose: it is **advisory
context** that can influence an evaluation, but it is never authoritative
regulatory evidence and can never reorder the hierarchy.

## Core Engineering Decisions

### Authoritative Retrieval Before Reasoning

The pipeline runs security → retrieval → deterministic rules → LLM → verification.
Regulatory text is always fetched and made usable before any reasoning begins.
If retrieval fails, the clause resolves to `NEEDS_REVIEW` — the system will not
guess.

### LLMs Do Not Control Evidence Provenance

The model is instructed to reference **only** the provided regulation text, and
evidence provenance (`source`, `retrieved_at`, `retrieval_method`, `version`) is
attached by the retrieval layer. The model never manufactures where evidence
came from. Every quoted `text_span` must also appear **verbatim** in the
retrieved regulation text (case, whitespace and quote style are normalized);
an invented or paraphrased quote fails verification and the clause is routed
to `NEEDS_REVIEW`.

### Every Verdict Records Which Regulation Text It Used

Regulations get amended. A verdict that was right against the December text
can look wrong when read against the text after a March amendment. So every
verdict records the **as-of date** of the CFR text it was judged against:

- If the API is given a title and section (`cfr_title`, `cfr_section`) and no
  text, it fetches the section from the eCFR versioner **as of `cfr_date`**
  (default: the latest published date) and records the date it used.
- If the caller pastes the regulation text, they can say what date it is from
  (`cfr_date`). Without a date the verdict is returned as **unpinned**
  (`cfr_pinned: false`); the system never invents a date.
- Each response carries `cfr_as_of`, `cfr_source` (`ecfr`, `caller_supplied`
  or `none`) and `cfr_pinned`; each evidence passage carries the date and section.

`GET /regulation-changes` asks the eCFR version history whether a section was
amended after a given date, and `GET /analyses/{id}/regulation-changes` does
that for every clause of a saved analysis (one lookup per section and date;
undated evidence is listed as unpinned). A change means "re-check this
verdict", not "the verdict is wrong": nothing is re-judged automatically.
The 35 eval cases are frozen to the text as of 2026-11-25 (`cfr_date` in
`eval/cases.jsonl`). Suggested in issue #1.

### Compliance Memory Is Advisory

Verified historical outcomes are stored in an append-only JSONL store and can be
surfaced as labeled `HISTORICAL_CONTEXT` (data, never instructions). Memory:

- never establishes or replaces a CFR requirement
- is injected only into the user prompt, never the system instructions
- cannot trigger a verdict reuse unless current authoritative retrieval is usable
- is **not** auto-indexed when it participated (prevents feedback loops)

### Human Review Does Not Overwrite Automated Results

A reviewer decision transitions an explicit lifecycle and appends an immutable
event; it never rewrites the original `ComplianceResult`, evidence, or audit
trail.

### PostgreSQL Is Optional

`file` is the default and fully self-contained. PostgreSQL is an explicit opt-in
that adds queryable history and the review workflow. There is **no silent
fallback** — misconfiguration fails clearly.

### Fail-Open vs Fail-Fast Boundaries

- **Evaluation path**: optional persistence/memory failures are logged and
  never fail a successful compliance analysis (fail-open).
- **Configuration path**: an invalid backend or unreachable configured database
  fails fast rather than silently degrading (fail-fast).

## Human-in-the-Loop Review

```
NEEDS_REVIEW
    ↓
UNDER_REVIEW
    ↓
APPROVED / REJECTED / ESCALATED
```

- **Optimistic concurrency** — a decision carries an `expected_version`; a stale
  write is rejected instead of overwriting another reviewer.
- **Immutable decision events** — every transition is appended to an audit log.
- **Original results preserved** — the automated result, evidence, and audit are
  never modified by review.

## Dashboard

A server-rendered Jinja2 dashboard is served by the API at `/dashboard`:

- **Overview** — aggregate compliance metrics and recent analyses
- **Analysis history** — paginated, filterable list with click-through
- **Analysis detail** — clause results, authoritative CFR evidence, verification,
  audit, and memory-participation indicator
- **Review queue** — actionable `NEEDS_REVIEW` items with state filters
- **Review detail** — automated result, evidence, verification/audit, memory
  context, immutable decision history, and a decision form (valid transitions
  only)

Authoritative CFR evidence and advisory historical memory are visually distinct
— memory is never presented as regulation. No screenshots are bundled; run the
app and visit `/dashboard`.

## Quick Start

Prerequisites: Python 3.12+, `uv`, and a working `eCFR` connection. An LLM key is
only needed for the LLM-fallback evaluation step.

### File persistence (default)

```bash
cp .env.example .env       # fill in credentials if desired
uv sync --extra dev
uv run uvicorn api:app --host 0.0.0.0 --port 8000
open http://localhost:8000/dashboard
```

Enable on-disk report persistence by setting `CFR_REPORTS_DIR=reports` in `.env`.

### PostgreSQL (opt-in)

```bash
# 1. Configure the backend + DSN
CFR_PERSISTENCE_BACKEND=postgres
CFR_DATABASE_URL=postgresql://user:pass@host/db

# 2. Apply the versioned schema (idempotent, safe to re-run)
uv run python scripts/migrate.py --dsn "$CFR_DATABASE_URL"

# 3. Start the API (fails fast at startup if the DB is unreachable)
uv run uvicorn api:app --host 0.0.0.0 --port 8000
```

### Docker Compose (reproducible local stack)

```bash
docker compose up -d --build
open http://localhost:8000/dashboard
```

The Compose stack runs the app + PostgreSQL 16 with a named volume, a one-shot
migration service, and health checks. The app waits for migrations to complete.

## Environment Variables

| Variable | Requirement | Purpose |
|---|---|---|
| `LLM_API_KEY` | Optional (LLM) | Credential for any OpenAI-compatible endpoint (falls back to `OPENAI_API_KEY`) |
| `LLM_BASE_URL` | Optional | LLM endpoint (default `https://api.openai.com/v1`) |
| `LLM_MODEL` | Optional | LLM model id (default `gpt-4o-mini`) |
| `OPENAI_API_KEY` | Optional | Fallback OpenAI-compatible credential |
| `ECFR_BASE_URL` | Optional | eCFR API base URL |
| `CFR_REPORTS_DIR` | Optional (file backend) | Enable report persistence |
| `CFR_PERSISTENCE_BACKEND` | Backend-specific | `file` (default) or `postgres` |
| `CFR_DATABASE_URL` | Backend-specific | PostgreSQL connection string |
| `CFR_MEMORY_ENABLED` | Optional | Enable advisory Compliance Memory |
| `CFR_MEMORY_DIR` | Optional | Memory store directory |
| `CORS_ORIGINS` | Optional | Allowed CORS origins |
| `JAEGER_AGENT_HOST`/`PORT` | Optional | Best-effort tracing export |

Never commit a real `.env`; it is git-ignored and excluded from Docker builds.

## Supporting Sources (optional)

Off by default. When switched on, each verdict can carry a few related US
statutes and court opinions from the [Vaquill AI](https://www.vaquill.ai) API
in a `supporting_sources` list, as further reading next to the CFR evidence.

- Needs both `SUPPORTING_SOURCES_ENABLED=true` and `VAQUILL_API_KEY`. With
  either missing, no request is made and responses are unchanged.
- Advisory only. Sources are attached after the verdict is final and never
  change the status, confidence or audit trail.
- Every quote is checked word for word against the full text of the source
  with the same `span_is_grounded` check used for CFR quotes. A source whose
  quote does not match is dropped.
- Only the clause title and the matched CFR citation are sent, never the
  contract text. If the API is down or slow the list is simply empty.

## API Endpoints

| Endpoint | Method | Description |
|---|---|---|
| `/health` | GET | Liveness check |
| `/health/ready` | GET | Readiness (reflects backend usability) |
| `/evaluate-clause` | POST | Evaluate a single clause (pass `cfr_title` + `cfr_section` to fetch the text from eCFR, `cfr_date` to pin a version) |
| `/evaluate-bulk` | POST | Evaluate a batch (max 200), optionally persist |
| `/analyses` | GET | Paginated analysis history |
| `/analyses/{analysis_id}` | GET | Full immutable report |
| `/analyses/{analysis_id}/regulation-changes` | GET | Which cited sections were amended after each verdict's as-of date |
| `/regulation-changes` | GET | Was a section amended after a date? (`cfr_title`, `cfr_section`, `since`) |
| `/reviews` | GET | Review queue (defaults to actionable) |
| `/reviews/{analysis_id}/{clause_id}` | GET | Full review view |
| `/reviews/{analysis_id}/{clause_id}/decide` | POST | Record a review decision |
| `/dashboard` | GET | Server-rendered review dashboard |
| `/api/docs` | GET | Interactive OpenAPI docs |

## Testing

```bash
# Offline suite (no external services required)
uv run pytest --deselect tests/test_live_llm_integration.py -q

# Optional PostgreSQL integration tests (clean-skip without a test DB)
CFR_TEST_DATABASE_URL=postgresql://user:pass@host/db uv run pytest tests/test_postgres_integration.py

# Live LLM tests (require an LLM key + network)
uv run pytest tests/test_live_llm_integration.py

# All 8 MCP tools against the live eCFR API
uv run python scripts/smoke_live_mcp.py

# Lint
uv run ruff check .

# What CI runs: everything above, with a stubbed LLM reply for the live tests
CFR_STUB_LLM=1 LLM_API_KEY=stub CFR_TEST_DATABASE_URL=postgresql://... uv run pytest -q
```

Current validation: **496 tests**, all passing. 479 run offline with no
services; 11 need PostgreSQL and 6 need an LLM key, and those skip cleanly
when it is missing. CI (GitHub Actions) runs all 496 on every push, with a
real PostgreSQL 16 service and a stubbed LLM reply, plus lint and a Docker
build that must answer `/health`. Beyond example-based tests the suite includes:

- **Property-based tests** (Hypothesis) — invariants checked on thousands of
  random inputs: any whole-word excerpt of a regulation is grounded and any
  quote that starts mid-word or uses words not in it is not; the XML parser
  keeps every word around inline tags; sanitizers are idempotent; scoring
  never counts an error as correct.
- **MCP end-to-end tests** — a real FastMCP client calls all 8 tools on the
  real server with the eCFR API simulated at the HTTP layer: validation,
  date resolution, caching, retries on 429/5xx, 404 and malformed-XML handling.
- **API fuzzing** — random and hostile request bodies and path IDs must get a
  deliberate 4xx, never a 500 or a leaked traceback.
- **Prompt-injection corpus** — 22 attacks (plus random obfuscations: case,
  spacing, zero-width and full-width characters) must be flagged; the 35 eval
  clauses, 35 real regulation texts and sample contracts must not be.
- **Concurrency** — 8 reviewers deciding the same clause at once against real
  PostgreSQL: exactly one wins, the rest get a version conflict.
- **API / pipeline parity** — the REST API and the evaluated pipeline are
  separate code paths; for all 35 eval cases and 7 kinds of LLM answer
  they must reach the same verdict, so the API behaves like the results.
- **Date pinning and change checks** — every API verdict is pinned to a
  dated eCFR version or marked unpinned (never an invented date); eCFR
  outages give `Needs Review`, not a 500; amendments are counted only for
  the cited section and only after the verdict's date.
- **LLM-reply fuzzing** — malformed model output (bad JSON, NaN or text
  confidence, odd status spellings, wrong evidence types) yields a valid
  result or a counted error, never a crash or invented certainty.

## Evaluation

`eval/` compares four systems on **35 hand-labeled clauses** across 7 CFR
sections (HIPAA breach notice and privacy admin, FAR basic safeguarding, OSHA
reporting, Part 11 electronic records, Uniform Guidance record retention, GLBA
Safeguards Rule), each scored against the real eCFR text. Labels are
human-verified (15 Compliant, 16 Non-Compliant, 4 Needs Review). Method and
how to re-run: [`eval/README.md`](eval/README.md).

**Results** — model `openai/gpt-oss-120b` (Groq). Naive RAG and pipeline run
3 Dec 2026; plain LLM and rules rows from 2 Dec (same model and labels).
Raw output: [`eval/results/openai_gpt-oss-120b-20261203-051525.md`](eval/results/openai_gpt-oss-120b-20261203-051525.md).
Browse every case: [results explorer](https://vvxranjan.github.io/cfr-compliance-mcp-v2/)
(`docs/index.html`, generated by `scripts/build_site.py`; a test fails if it drifts from the data).

| System | Accuracy | Wrong decisions | Quotes not in the regulation | Accepted with a fake quote | Errors |
|---|---|---|---|---|---|
| Plain LLM (no retrieval) | 30/35 (86%) | 5 | 41 / 41 | 35 | 0 |
| Naive RAG (retrieval, no checks) | 30/35 (86%) | 5 | 0 / 45 | 0 | 0 |
| Rules decide (no LLM) | 16/35 (46%) | 19 | 0 / 35 | 0 | 0 |
| **This pipeline** | 30/35 (86%) | 5 | 0 / 40 | 0 | 0 |

What it shows:

- **Accuracy alone hides the risk.** The plain LLM gets 86% of verdicts
  right, yet every one of its 41 quotes from the regulation is invented.
  A reviewer checking its citations would find nothing to stand on.
- **Retrieval is what removes the fabrication.** Giving the model the
  real regulation text took invented quotes from 41/41 to 0 in this run.
- **Verification is a safety net, and it fires rarely.** In this run the
  pipeline and naive RAG gave identical verdicts. In an earlier run
  (2 Dec, [`…-20261202-071645`](eval/results/openai_gpt-oss-120b-20261202-071645.md))
  naive RAG accepted 2 answers built on quotes that are not in the
  regulation (c003, c016, re-checked with the current verifier); the
  pipeline caught both and sent them to human review. Its value is the
  rare case, not the average one.
- **Every system over-commits on unclear clauses.** None of the four
  returned `Needs Review` on any case, and all of them missed the 4
  clauses whose correct answer is `Needs Review`. Those are 4 of the 5
  wrong decisions. This is the main open problem.
- **Hard-coded rules should not decide.** Letting the deterministic rules
  issue verdicts was wrong on 19 of 35, which is why they are advisory.

The eval also found two bugs in the verifier itself, both fixed with
tests: quotes matching part of a word ("less the …" inside "unless the …")
counted as verbatim, and a non-breaking hyphen ("toll‑free") made real
quotes look fabricated.

Limits, stated plainly: 35 cases and one model is a small benchmark, and
results vary between runs of the same model, so small differences are not
significant. Median latency is about 10 s per clause for both retrieval
systems (p95 about 20 s).

## Project Structure

```text
agent/
  compliance_pipeline.py   # orchestration + authority order
  compliance_agent.py      # LLM evaluation
  security.py              # prompt-injection + input defenses
  deterministic_rules.py   # LLM-free rule signals (advisory by default)
  verification_agent.py    # evidence/consistency verification
  memory.py / memory_store.py  # advisory compliance memory
  reporting.py             # report persistence
  persistence/             # File / Postgres / in-memory repositories + review lifecycle
api.py                     # FastAPI service
dashboard.py               # server-rendered dashboard routes
templates/ static/         # dashboard UI
migrations/                # versioned SQL migrations
src/cfr_compliance_mcp/    # FastMCP server + eCFR client + tools
eval/                      # labeled evaluation: cases, runner, published results
scripts/                   # live MCP smoke test, results-site builder, migrations
site/ docs/                # results explorer: template and generated page (GitHub Pages)
tests/                     # offline, property, fuzz, integration, live suites
benchmark/                 # orchestration harness with a stub LLM (speed, not accuracy)
compose.yaml  Dockerfile  pyproject.toml  uv.lock
```

## Tech Stack

**AI / LLM** — FastMCP, eCFR retrieval, deterministic rules, configurable
OpenAI-compatible LLM, verification, advisory memory

**Backend** — Python 3.12+, FastAPI, Pydantic v2, httpx, structured logging

**Persistence** — filesystem JSON reports (default) + optional PostgreSQL
(`psycopg 3`, versioned SQL migrations)

**Infrastructure** — Docker, Docker Compose, health/readiness endpoints

**Testing** — pytest, Hypothesis (property-based), offline + PostgreSQL integration + live LLM

## What This Project Demonstrates

- **Agentic AI system design** — a full retrieval → reason → verify → decide
  pipeline with explicit boundaries
- **MCP tool integration** — a typed server wrapping a real regulatory API
- **LLM orchestration** — deterministic + probabilistic control flow
- **Retrieval and evidence grounding** — provenance-first design
- **AI security boundaries** — prompt-injection defense and input sanitization
- **Human-in-the-loop workflows** — explicit review lifecycle with audit
- **Transactional persistence** — optimistic concurrency and immutable events
- **API engineering** — validated request/response models, structured errors
- **Dockerized deployment** — reproducible builds and a Compose stack
- **Evaluation discipline** — human-verified labels, baselines, published
  raw results, and limits stated next to the numbers
- **Testing and integration validation** — offline, PostgreSQL, and live suites

## Current Limitations

- No system in the eval ever answers `Needs Review` on a genuinely unclear
  clause; all 4 such cases are forced into a verdict
- The change check reports amendments; it does not re-run old verdicts
  against the new text (a person decides whether to re-evaluate)
- A date the caller gives for pasted text is taken on trust
- `reviewer_identity` is an unauthenticated placeholder (no auth system yet)
- PostgreSQL is single-instance (no distributed orchestration)
- Live LLM tests depend on external provider availability
- Compliance Memory is intentionally local and advisory
- The system does not automatically execute remediation

## Roadmap

- Calibrate abstention so unclear clauses return `Needs Review`
- A live "try a clause" demo (the API can now fetch eCFR text itself)
- Optional second provider for the statute behind a rule and court opinions
  on it (issue #1), off unless configured
- Authenticated reviewer identities and role-based access control
- Production observability and richer audit reporting
- Background job processing for long-running evaluations
- A larger benchmark (100+ cases) and runs across several models
- Multi-node deployment support

---

*AI-assisted compliance analysis is not a substitute for legal or regulatory
professionals. Non-trivial findings are routed to human review; nothing in this
system autonomously issues legal authorization.*

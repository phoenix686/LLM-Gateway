# Tomato AI gateway

Local OpenAI-compatible chat gateway with Anthropic and Google Gemini. The gateway has persistent team and key registration, policy-driven routing, non-streaming and SSE completions, function-tool round trips, admission controls and per-attempt accounting. Milestone 2 has local synthetic integration evidence and an approved bounded real-provider routing and fallback smoke; architectural review and public acceptance remain pending.

The current implementation and service boundaries are described in [ARCHITECTURE.md](ARCHITECTURE.md). General real-provider traffic remains disabled until required privacy controls are implemented.

## Feature status

The local Day 1 gateway is verified with two real providers. Every public/live acceptance gate remains pending until the release is deployed and tested independently.

| Requirement | Feature | Status | Evidence or remaining work |
|---|---|---|---|
| M1 | OpenAI-compatible gateway | Local and real-provider verified | Authenticated text, SSE, tool calls/results, evaluator hooks and team primary selection; public acceptance pending. |
| M2 | Routing and resilience | Locally verified; review pending | Policy ranking, bounded retry/fallback, Redis breakers and request-local chaos exercise the application boundary. An approved six-call loopback smoke verified both actual provider identifiers and both real chaos directions, including streaming. |
| M3 | Budgets and rate limits | Local synthetic verification | PostgreSQL reservations and settlement, cached-token categories, recovery, per-key RPM and shared concurrency leases are exercised locally; missing or unpriceable usage requires operator reconciliation. |
| M4 | Semantic cache | Locally tested; review pending | Tenant/policy/model-scoped pgvector cache, local embeddings, TTL and deny-first FAQ eligibility; future evaluation and shadow worker bypass remains unverified. |
| M5 | Guardrails | Locally tested; review pending | Local Presidio and deterministic recognizers, blocked topics, stream sanitization and one bounded schema repair; broad privacy guarantees and public deployment are not claimed. |
| M6 | Prompt registry and evaluation | Planned | Immutable versions, datasets, experiments and promotion pending. |
| M7 | Observability | Partial foundation | Request correlation and provider headers exist; durable asynchronous traces and dashboards pending. |
| M8 | Refund agent | Planned | Mock orders, gateway-only tool loop and traceable confirmation pending. |
| E1 | Engineering | In progress | Reproducible local setup, migrations, Windows/Linux test suite and CI configuration present; hosted CI, deployment and public verification pending. |
| G1 | Admin UI | Planned | Control plane and UI pending. |
| G2 | Load testing | Planned | No concurrency or latency benchmark results claimed. |
| G3 | Shadow traffic | Optional / planned | Sampled comparison traffic pending. |
| B1–B3 | Bonus features | Optional / planned | MCP analytics, A/B assignment and Hindi PII benchmark pending. |

## Local setup on Windows

Use Python 3.11 and Docker Desktop. In PowerShell, create and activate your project virtual environment or use its Python directly.

```powershell
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.lock
$env:POSTGRES_PASSWORD = 'synthetic-local-only'
docker compose up -d --wait
$env:DATABASE_URL = 'postgresql+asyncpg://tomato:synthetic-local-only@127.0.0.1:15432/tomato'
$env:REDIS_URL = 'redis://127.0.0.1:16379/0'
.venv/Scripts/python -m alembic upgrade head
$env:RUN_LOCAL_INFRA_TESTS = '1'
$env:TEST_TEAM_CREATION_RPM = '500'
.venv/Scripts/python -m pytest -q
```

The example password is for the isolated synthetic test database only. Both data services publish to loopback. Use the configured password in your own environment. On managed Windows execution environments which restrict asyncio socket-pair creation, run the tests from an ordinary local terminal.

Start the application for local health checks with `python -m uvicorn apps.gateway.main:app --host 127.0.0.1 --port 8000 --no-access-log`. `GET /healthz` reports liveness. `GET /readyz` requires the actual safety controls for normal real traffic. The integration tests inject deterministic upstream transports; the approved real smoke injects a bounded network transport and starts the gateway on a temporary loopback port.

Configure real credentials privately via process environment or the existing ignored .env (see .env.example). The default test-model catalog is used when an explicit provider model is absent. Real smoke scripts require separate approval for new paid scope and RUN_REAL_PROVIDERS=1. They must use synthetic inputs only.

## HTTP contract examples

With evaluator hooks enabled in an approved local test environment:

```http
GET /api/eval/providers

POST /api/eval/team
Content-Type: application/json

{"rpm":60,"budget_inr":100,"blocked_topics":[]}
```

The team endpoint returns a newly issued key once, for use in the Authorization header. The following example shows the gateway's standard OpenAI-compatible chat contract.

```http
POST /v1/chat/completions
Authorization: Bearer <team-key>
Content-Type: application/json

{"model":"auto","messages":[{"role":"user","content":"Hello"}],"stream":true,"stream_options":{"include_usage":true}}
```

The local OpenAI SDK integration tests include non-streaming, streaming, authentication and tool-call examples in `tests/test_gateway_sdk.py`. The real loopback test is `scripts/gateway_smoke.py` and is opt-in with bounded calls. No demo credentials or provider keys are committed.

## Milestone 1 verification

- Windows local suite: 29 tests passed in 19.43s; after renaming request models, 29 passed in 36.00s.
- Linux container suite: 29 tests passed in 21.41s after a fresh PostgreSQL migration.
- Real native provider smoke: six approved generation calls each on Anthropic and Gemini.
- Real gateway smoke: twelve approved generation calls through the official OpenAI SDK and a temporary localhost gateway. Both providers passed text and tool round trips, non-streaming and streaming.
- No public deployment verified. The normal gateway rejects real chat until mandatory privacy controls are implemented.

See [ARCHITECTURE.md](ARCHITECTURE.md) for implementation boundaries and trade-offs, and [AI_USAGE_LOG.md](AI_USAGE_LOG.md) for the AI-assisted development record.

## Milestone 2 local verification

The gateway dispatch path uses versioned prices and exchange rates, team routing policies, bounded retries and fallback, Redis admission and PostgreSQL reservations. The test suite exercises these together against deterministic upstream servers. Windows: 96 passed with an isolated real-price test catalog and a synthetic rehearsal of the smoke harness. Linux: fresh migration to 0010 and 90 passed, 6 optional real-price catalog cases skipped. Separately, on 22 December 2026 the owner-approved loopback smoke sent six bounded synthetic-prompt generation calls to real Anthropic and Gemini, verifying explicit routing and forced fallback in both directions, including streams, and six settled ledger entries. Provider-reported usage gives an estimated $0.0000143 at the configured list prices; actual invoices were not checked.

Catalog setup requires explicit dated price and INR exchange-rate snapshots; `python -m scripts.configure_catalog --help` describes the local operator workflow. Known cache-read and cache-write categories settle at their pinned rates; missing or unpriceable usage is retained for reconciliation rather than assumed free. Existing price versions are immutable: install a new price version to add cache rates. `python -m scripts.reconcile_finance --help` describes the local audited recovery workflow. Neither script makes provider calls. Further runs of `scripts.milestone2_real_smoke` require fresh authorization and its opt-in environment flag.

## Milestone 3 development

Install the pinned dependencies in `requirements.lock`; the local English Presidio language model is included in that lock. Run `python -m scripts.provision_embedding` to obtain the pinned public MiniLM model and verify its weights, then set `LOCAL_EMBEDDING_PATH` to that directory. Embedding inference runs locally on CPU. Cache policies default to disabled and currently recognize a narrow set of public refund-policy FAQ questions with explicit `temperature: 0`. Models that do not accept that setting are therefore not cache eligible. A missing embedding model safely bypasses the cache; a missing privacy scanner fails closed. The regular real-provider path remains gated pending privacy review. See [ARCHITECTURE.md](ARCHITECTURE.md) for streaming, validation and privacy limitations.

For local operator use, `python -m scripts.configure_cache --team <team-uuid> --enabled true` previews a new policy version. Add `--apply` to create it; `--threshold` and `--ttl` configure similarity and expiry. `python -m scripts.cache_metrics` shows aggregate counters. These scripts use local infrastructure credentials supplied through the process environment; they are not public administration APIs.

For example, after installing the pinned dependencies in the project virtual environment:

```powershell
.venv/Scripts/python -m scripts.provision_embedding
$env:LOCAL_EMBEDDING_PATH = (Resolve-Path '.codex-deps/models/all-MiniLM-L6-v2').Path
```

The model directory is not bundled into the container image; mount it read-only and set `LOCAL_EMBEDDING_PATH` inside the container if cache use is required.

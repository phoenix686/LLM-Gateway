# Tomato AI gateway

**Synthetic data only.** The demo must not be used with real customer data. The privacy scanner cannot guarantee detection of every sensitive value, and gateway budgets do not guarantee a cap on provider invoices.

OpenAI-compatible chat gateway with Anthropic and Groq as active demo providers. The gateway has persistent team and key registration, policy-driven routing, non-streaming and SSE completions, function-tool round trips, admission controls and per-attempt accounting. Gemini remains in historical diagnostics and test fixtures only; it is no longer active demo dispatch.

The active Groq model is `openai/gpt-oss-20b`. Current Groq documentation lists chat, streaming and tool use, a 131,072-token context and 65,536 max completion, and Developer-plan list prices of $0.17/M input and $0.36/M output. Groq documents a 50% cached-input discount for this model. Groq’s published free-tier table gives 10 RPM, 100 RPD, 8K TPM and 200K TPD for this model; account-specific limits still need confirmation in the Groq console. No billing upgrade is required or authorized.

The live demo is limited to synthetic data. Real provider dispatch is behind authentication, privacy scanning, rate limits and ₹50 global / ₹10 evaluator-team gateway budgets. These limits do not guarantee a provider invoice cap. In a clean browser session, `/healthz`, `/readyz`, and `/api/eval/providers` returned HTTP 200; the catalog lists Anthropic and Groq. The deployed evaluator flow was exercised: provider GET returned the required response, team POST returned its required `api_key` response, and that key authenticated a standard OpenAI Python SDK chat request using `model="auto"`. Policy selected Anthropic `claude-haiku-5-5`; usage was 30 input / 4 output tokens as reported by the provider, and the temporary test key was revoked immediately. The public GET was verified in an unauthenticated browser; team creation and chat were verified against the actual app over its internal service network, not externally from a logged-out browser. The live ledger was 33 `SETTLED` and 5 `UNKNOWN`; all five unknown reservations remain held and unchanged. Global spend was ₹0.157635562 and reserved amount ₹0.073138463 against the ₹50 ceiling. No prompt v1/v2 comparison across Anthropic and Groq was run. The scanner cannot detect every sensitive value, and no provider invoice cap is guaranteed.

The synthetic refund playground supports temporary, process-local follow-up context and requires explicit order/reason selection and a separate refund confirmation. Context is limited to four exchanges and 8 KiB per session, expires after 15 minutes of inactivity or session expiry, and disappears on restart. The service is deployed at [refund.35.208.67.190.sslip.io](https://refund.35.208.67.190.sslip.io). The public page and sign-in screen load without authentication. An authenticated synthetic approval was verified through the deployed service for ₹123.45 using the mock refund mutation; no real payment was made.

### Demo and test access

Local test logins are created from the private `REFUND_DEMO_LOGIN` and `REFUND_DEMO_PASSWORD` environment variables in the setup below. The live synthetic demo credentials are provisioned privately on the VM and are not stored in Git. The supplied submission form has fields for the public repository, live link, and project description; it has no private credential field. Therefore an evaluator can reach the public pages and use the evaluator hooks, but cannot sign in to the dashboard or refund playground without a reviewer login. Provide that login through an event-approved private channel if one exists. Never put demo passwords, gateway keys, admin credentials, or provider keys in this public README. If no private channel is available, the dashboard/refund experience is not self-service for evaluators.

## Feature status

This table separates live checks from remaining acceptance work. Local tests and mock-provider tests do not count as live provider evidence.

| Requirement | Feature | Status | Evidence or remaining work |
|---|---|---|---|
| M1 | OpenAI-compatible gateway | Partial; basic evaluator contract flow verified | Health/readiness/provider catalog return 200. Evaluator GET, team creation and a standard SDK `auto` chat succeeded against the deployed app; `auto` selected Anthropic and returned 30 input / 4 output provider-reported tokens. Public GET was checked logged out; team creation/chat were checked inside the service network. Full streaming/tool compatibility remains partial. |
| M2 | Routing and resilience | Partial | A historical Groq-to-Anthropic fallback is evidenced by a gateway trace. Neither fallback direction was rerun in this checkpoint, so current fallback behavior remains unverified. |
| M3 | Budgets and rate limits | Caps configured; five unknown attempts held | ₹50 global and ₹10 evaluator-team budgets remain configured. Current live DB aggregate was 33 `SETTLED`, 5 `UNKNOWN`; all five unknown reservations remain held and unchanged. Global spend was ₹0.157635562 and reserved amount ₹0.073138463. Gateway budgets are not provider invoice caps. |
| M4 | Semantic cache | Locally tested; review pending | Tenant/policy/model-scoped pgvector cache, local embeddings, TTL and deny-first FAQ eligibility. Evaluation and shadow credentials bypass the cache in gateway tests; a shadow worker does not yet exist. |
| M5 | Guardrails | Targeted fixes deployed; one live tool stream passed | The 503 trace with `sensitive_identifier` occurred before the latest gateway restart. The updated validator passed an in-container predicate check, then one streamed Anthropic tool call passed with scanning enabled. The trace does not identify which field was rejected, so the exact cause of that earlier failure remains unproven. The scanner cannot guarantee detection of all sensitive data. |
| M6 | Prompt registry and evaluation | Small live synthetic run completed; 2x2 acceptance open | Run `890753d1-0a39-460f-b243-61b1cb9f0dfa` completed 4/4 cases with zero failures and provider-reported usage: two results per model (Anthropic `claude-haiku-5-5`, Groq `openai/gpt-oss-20b`), ₹0.009814 gateway-accounted cost. A separate live evaluator-hook chat also succeeded. This is not the required 30-case × 2 prompt versions × 2 models experiment. Continuous worker recovery remains unverified; older partial runs were not replayed. |
| M7 | Observability | Partial | Metadata-only Redis trace projection and tenant-scoped metrics are live. Four successful Anthropic refund-session traces are present in PostgreSQL with 4,136 provider-reported tokens and ₹0.054832084 gateway-accounted cost. The dashboard did not visibly confirm these rows in this check; reviewer authentication and selected-team scope need a visual pass. Historical provider correlation and unknown reconciliation remain open. |
| M8 | Refund agent | Synthetic approval verified; reviewer UI access incomplete | A synthetic proposal and explicit approval completed through the deployed service for ₹123.45 using the mock refund mutation; no real payment occurred. Four session-scoped Anthropic traces and their cost are in PostgreSQL. Evaluators still need a private reviewer login; dashboard trace visibility was not confirmed. |
| E1 | Engineering | Prior hosted integration suite passed; latest status badge green | With isolated PostgreSQL/Redis and the local embedding model: 322 pytest passed, 1 skipped. Hosted run `52095397221` passed on commit `40cc405`; the public repository showed a green status indicator on `6799471`, but its exact test summary was not retrieved for this checkpoint. |
| G1 | Admin UI | Local tests and desktop refund path checked | 28 JavaScript tests passed and desktop refund proposal/denial was exercised. Mobile, screen-reader, complete keyboard and live service-down checks remain open. |
| G2 | Load testing | In progress | Source-clone synthetic benchmark documented below; exact gateway-only overhead and real-provider load remain unverified. |
| G3 | Shadow traffic | Optional / planned | Sampled comparison traffic pending. |
| B1 | MCP spend analytics | Private service deployed; authenticated SDK gap open | Container is on the private Docker network with no published port. Its DB role can SELECT the four required tables and cannot UPDATE; invalid bearer requests return 401. No MCP token exists yet, so authenticated initialize/list/call remains unverified. |
| B2–B3 | Bonus features | Optional / planned | A/B assignment and Hindi PII benchmark pending. |

### Evaluation scope clarification

This Tomato Gateway repository has not completed a prompt v1/v2 comparison across both active models. Its only live evaluation evidence remains the earlier four-case run: two cases for Anthropic and two for Groq, with no complete 30-case-per-prompt matrix. Earlier v1/v2 Liquid results discussed in the separate `always-on` checkout belong to a different project and must not be presented as Anthropic/Groq gateway results.

The full 30-case × 2-prompt × 2-model matrix would send 60 Groq generations and 60 Anthropic generations through the evaluation worker. The worker makes one completion request per result and does not add provider token-count calls. Groq's published Free Plan limit for `openai/gpt-oss-20b` is 100 requests/day and 10 requests/minute, so the 60 Groq generations fit the published daily request count if paced; the 8K tokens/minute ceiling and account-specific quota still need validation against the chosen cases. The separate private evaluation harness's token-count preflight is hard-coded for Anthropic and Gemini and cannot run this Groq matrix. No comparison was run after the live privacy failure.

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

For the optional containerized local services, first migrate the database as above, set `INTERNAL_DATABASE_URL` to the same database using host `postgres` and port `5432`, then run `docker compose --profile local-app up -d`. The gateway and control ports bind only to `127.0.0.1` on the host. The evaluation worker has a separate `evaluation` profile and remains disabled by default. URL-encode any special characters in the database password.

Configure real credentials privately via process environment or the existing ignored .env (see .env.example). The default test-model catalog is used when an explicit provider model is absent. Real smoke scripts require separate approval for new paid scope and RUN_REAL_PROVIDERS=1. They must use synthetic inputs only.

The separate control-plane service can be started locally with `python -m uvicorn apps.control.main:app --host 127.0.0.1 --port 8001 --no-access-log` after applying migrations. Provision an administrator with `python -m scripts.provision_control_admin` using private `CONTROL_ADMIN_LOGIN` and `CONTROL_ADMIN_PASSWORD` environment values; `CONTROL_ADMIN_TEAM_ID` optionally scopes access to one team, and `CONTROL_ADMIN_ROLE` may be `admin` or `viewer`. The password must contain at least 16 characters. The command does not print it. Admin login returns a scoped bearer session; team gateway keys do not grant administrator access. Do not expose this local service publicly without a separate security and deployment review.

### Optional read-only MCP analytics bonus

The isolated `apps.mcp_server` service exposes one Streamable HTTP MCP tool at `/mcp`: `get_top_spending_team_yesterday`. Install the official SDK with `python -m pip install -e '.[mcp]'` and apply `alembic upgrade head` (migration 0039) using the control-plane database credentials. Run with `MCP_DATABASE_URL` set privately to a dedicated read-only PostgreSQL account, then start `python -m uvicorn apps.mcp_server.main:app --host 127.0.0.1 --port 8003 --no-access-log`. Grant that account only `USAGE` on the database schema and `SELECT` on `mcp_read_tokens`, `teams`, `usage_attempts`, and `usage_ledger`. The service makes no provider calls. Keep it loopback/private unless a separately reviewed HTTPS route and allowed-host configuration are provided.

Only a global control-plane administrator can create or revoke MCP tokens using `POST /api/admin/mcp/tokens`, `GET /api/admin/mcp/tokens`, and `POST /api/admin/mcp/tokens/{id}/revoke`. Example request body for a team-scoped credential: `{"team_id":"<team UUID>","label":"analytics reviewer"}`. For a global comparison credential, set `team_id` to `null`. Both require the normal control-plane session in `Authorization: Bearer <control session>`. Copy the returned MCP bearer into the authorized MCP client's private credential store; it is shown once, and only its SHA-256 digest is stored. Revoke it by ID through the control API. Every MCP HTTP request checks revocation and expiry against PostgreSQL. The tool takes no team or date arguments, so callers cannot widen their scope.

“Yesterday” means the prior calendar day in `Asia/Kolkata`; local midnights form a half-open interval converted to UTC. Ranked spend is settled `usage_ledger.charge_inr`, grouped by `usage_attempts.created_at` (the same basis used by existing control-plane metrics). `PREPARED`, `POSSIBLY_SENT`, and `UNKNOWN` reservations are returned separately as unsettled count and reserved INR; they are not counted as spend. Ties at a positive maximum are reported together. If there was no settled spend, the winner list is empty.

The tool was smoke-tested using an actual official MCP SDK client over local Streamable HTTP and synthetic data. It is not wired into the deployment proxy or live VM. After migration, make a database role with no write privileges and run these grants as the schema owner (keep the password out of shell history and logs): `GRANT CONNECT ON DATABASE tomato TO tomato_mcp_reader; GRANT USAGE ON SCHEMA public TO tomato_mcp_reader; GRANT SELECT ON TABLE public.mcp_read_tokens, public.teams, public.usage_attempts, public.usage_ledger TO tomato_mcp_reader;`. Set `MCP_DATABASE_URL` privately to that role. Set `MCP_ALLOWED_HOSTS` only to the exact reverse-proxy host if later deployed; the default permits only loopback hosts.

Open `/admin` on the control-plane service for the dashboard. Overview, Traces, Prompts, Evaluations and Configuration organize the controls into workspaces; team and time selectors remain available across them. Overview and trace data are scoped to the selected team, while provider health is gateway-wide. Model breakdowns and selectable chart intervals link to filtered traces; hover or use the keyboard to inspect interval counts and error rates. Choose a time range from one hour to 30 days for team metrics and traces. Charts use 24 time buckets of best-effort traces; settled spend is grouped by actual model and attempt creation time, which differs from trace start time and requested model. Lists are paginated in groups of 50. Data refresh is manual.

Administrators can edit team settings and limits, create or revoke keys, create and activate policy versions, manage prompts and versions, and create evaluation datasets, start runs and approve eligible model scores. The policy editor and evaluation form load choices from the existing APIs; only enabled models are listed. The selected team's active policy is shown in Configuration. Prompt variables written as `{{name}}` are automatically declared as required strings of up to 4,096 characters; an advanced JSON schema can override these limits. Global administrators can also create teams, enable or disable models and add versioned model prices. Evaluation runs can incur gateway charges; dataset cases are entered as JSON and must not contain sensitive data. API authorization and confirmation apply to changes. New keys are shown once and cleared on refresh, team change or sign-out. The administrator token stays in browser memory; sign-out attempts server-side revocation and warns if that fails. The dashboard is not a public deployment.

The synthetic refund playground uses separate demo credentials and an interactive team gateway key. After migrating, set `REFUND_DEMO_LOGIN` and a private `REFUND_DEMO_PASSWORD` of at least 16 characters, then run `python -m scripts.provision_refund_demo` once to create a synthetic customer and sample orders. Set `REFUND_GATEWAY_KEY` to a separately provisioned active interactive team key and `GATEWAY_INTERNAL_URL` to the trusted gateway's `/v1/` URL. Start `python -m uvicorn apps.refund_agent.main:app --host 127.0.0.1 --port 8002 --no-access-log` and open `/playground`. Never commit these credentials; the gateway key stays server-side, while the browser receives a separate short-lived demo session token after login.

Selected evaluation runs show finished sample counts and allow administrators to choose a prompt-version/model experiment for score approval. A run's worker indicator is a short-lived Redis heartbeat for that specific team and run: a recent signal does not guarantee progress, and no signal does not prove why the worker is absent. Starting or observing a run never starts the worker; execution still requires the separate explicit run, credential and call-ceiling configuration described below.

Configuration's admin-only usage review lists selected-team uncertain attempts, incomplete settlements and unacknowledged reservation discrepancies. A possible send may still be in progress. Do not retry unknown usage or guess charges. An authorized operator must investigate and independently verify provider records before using the private `scripts.reconcile_finance` workflow. Its `list` command does not necessarily include incomplete settlements, which require investigation; the dashboard never modifies accounting.

In Traces, inspect a session by reference or from a selected trace. The session view joins recorded attempts and ledger charges with confirmed synthetic refunds, not model success. Attempts retain their session reference even if trace projection fails; counts can still be incomplete when a request has neither an attempt nor a recorded trace. The per-refund figure is a session-wide average of known ledger charges, not necessarily the total or a causal cost of each refund. Sessions created before migration 0038 are not automatically associated with a team; playground users must sign in again, and their earlier refund outcomes are not attributed retroactively.

The migration regression test requires `MIGRATION_TEST_DATABASE_URL` to point to a new, empty loopback PostgreSQL database whose name begins `tomato_migration_test_`, and `REDIS_URL` to point to disposable loopback Redis. It applies migrations and leaves synthetic records in that database; never use an existing database.

Global administrators can inspect gateway-wide trace-stream and dead-letter counts in Overview. Drop counters show only reports received by Redis; absent reports do not prove that no traces were lost. Worker group lag can be unavailable. Local synthetic tests cover trace-publisher failure without blocking settlement, pending-message recovery, duplicate projection and bounded dead-letter overflow; these are not a production outage or monitoring audit.

The public playground is synthetic-data-only and uses the gateway's real-provider path under the approved caps. The browser displays up to 50 messages. The server retains up to four sanitized exchanges for follow-up questions, subject to the limits in the conversation design; history is lost on restart. General questions do not require an order; order tools can access only the customer's explicitly selected order, and a refund proposal also requires a reason. The actual order ID stays server-side; the model sees a fixed selection label rather than a synthetic identifier. Only full refunds for eligible damaged or cancelled orders are supported. A separate confirm or deny action is required. Sign-out attempts to revoke the session server-side; if that fails, the UI reports that the session will expire automatically. Model text is not proof of a refund; only the structured confirmation result is authoritative. The live proposal path returned 503 during verification, so a complete live refund journey is not yet established.

Isolated synthetic tests recreate the gateway, control and playground applications against the same database to check persistence of team keys and policies, prompt versions and deployments, evaluation records, and a confirmed refund and session. A separate disposable check also replaced the PostgreSQL container while retaining its named data volume and restarted Redis, then verified the saved records and a synthetic gateway request. This does not verify backup and restore, Redis data retention after container replacement, recovery of live requests, or real-provider behavior.

The local trace projector is `python -m apps.trace_worker.worker`; the evaluation worker is `python -m apps.eval_worker.worker`, with an evaluation-purpose team key in `EVAL_GATEWAY_KEY` and the local gateway URL in `GATEWAY_INTERNAL_URL`. The worker is disabled unless `EVAL_RUN_ENABLED=true` is explicitly set, and it requires a specific `EVAL_RUN_ID` and `EVAL_MAX_CALLS` ceiling. Evaluations can consume provider quota and require explicit approval for paid traffic; normal real-provider gateway requests remain disabled. The included 30-case fixture contains synthetic decision cases, not measured model results. Failed or interrupted cases count in evaluation accuracy denominators; actual model scores require a completed, separately approved run.

`scripts/milestone4_real_eval.py` is a disabled-by-default private loopback harness prepared for a separately approved evaluation. It checks that the selected run exactly matches the synthetic fixtures, requires explicit call and budget settings, and checks provider-reported input-token estimates before generation. Token counts and cost calculations are estimates, not a guarantee of the final bill. Do not enable it without reviewing the privacy gate and obtaining approval for the precise paid scope.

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

The following benchmark was reported by the source clone; it was not rerun during this integration.

## Synthetic 50-client stream benchmark

On 25 December 2026, a Windows 11 host (Intel Core Ultra 7 165H, 22 logical CPUs, 31.43 GiB RAM, Python 3.11.14) ran the uncommitted code based on `db830ad`. The gateway and 50 loopback TCP clients shared one process; PostgreSQL and Redis ran in disposable local Docker containers. The provider was an in-process deterministic SSE stub, not a networked or real provider. Each response had four 10 ms-delayed chunks totaling 1,188 characters. Presidio and the local MiniLM embedding model were enabled. A dedicated team had RPM 5,000 and team/provider concurrency 64. After warm-up, each scenario ran three groups of 50 simultaneous clients. Forced fallback used the synthetic chaos hook and bypassed the cache.

| Scenario | Run | Residual p50 / p95 (ms) | End-to-end p50 / p95 (ms) | First content p50 / p95 (ms) | Requests/s |
|---|---:|---:|---:|---:|---:|
| Cache miss | 1 | 9,813 / 12,281 | 9,979 / 12,482 | 4,918 / 11,656 | 3.95 |
| Cache miss | 2 | 9,703 / 13,798 | 10,146 / 14,446 | 5,211 / 12,115 | 3.41 |
| Cache miss | 3 | 9,578 / 13,703 | 9,823 / 14,113 | 5,113 / 11,589 | 3.49 |
| Exact hit | 1 | 4,937 / 6,969 | 5,276 / 7,313 | 5,271 / 7,307 | 6.68 |
| Exact hit | 2 | 4,765 / 6,563 | 5,426 / 7,383 | 5,423 / 7,380 | 6.55 |
| Exact hit | 3 | 5,031 / 6,656 | 5,454 / 7,495 | 5,450 / 7,488 | 6.50 |
| Forced fallback | 1 | 6,750 / 7,625 | 7,168 / 8,425 | 4,782 / 6,687 | 5.79 |
| Forced fallback | 2 | 6,468 / 7,719 | 7,251 / 8,738 | 4,878 / 6,885 | 5.59 |
| Forced fallback | 3 | 7,015 / 8,188 | 7,397 / 8,762 | 5,244 / 7,152 | 5.59 |

This repeat completed 450/450 streams with the expected output size and 450 matching traces. The process averaged 1.27–1.41 CPU cores per run; sampled peak working set was 662–674 MiB, including the load generator and models but excluding database and Redis resources. Peak CPU and peak database/Redis resource use were not measured. These are local observations, not deployment capacity. An earlier nine-run measurement had one unexplained client `ReadError` in the third fallback run (449/450 streams completed); the repeat did not reproduce it. Both sets of per-request client and trace/stage records are retained in `benchmarks/`.

Residual is request elapsed time minus instrumented upstream waits, calculated per request. It includes local scheduling, network/backpressure and contention from the colocated load generator, and is not an independently validated gateway-only critical-path measurement. Its p95 is far above the 50 ms target; the target cannot be declared met or definitively assessed from this proxy. In the repeat, miss-path `stream_prefetch` stage p95 was 8,641–8,672 ms and `privacy_input` p95 was 1,547–2,110 ms; these stages can overlap waits and are not isolated CPU timings. Further profiling and independent gateway critical-path measurement are needed. Real-provider load testing requires separate approval.

The benchmark was subsequently repeated with a **separate client process** on the same host, eliminating shared event-loop contention. The gateway still used an in-process delayed provider stub and the same privacy/cache configuration:

| Scenario | Run | Residual p50 / p95 (ms) | End-to-end p50 / p95 (ms) | First content p50 / p95 (ms) | Requests/s |
|---|---:|---:|---:|---:|---:|
| Cache miss | 1 | 9,563 / 11,734 | 9,593 / 11,806 | 4,341 / 11,357 | 4.18 |
| Cache miss | 2 | 9,047 / 10,892 | 9,100 / 10,952 | 3,701 / 10,536 | 4.47 |
| Cache miss | 3 | 8,641 / 10,406 | 8,665 / 10,440 | 3,991 / 10,044 | 4.69 |
| Exact hit | 1 | 3,828 / 5,109 | 3,864 / 5,156 | 3,863 / 5,154 | 9.22 |
| Exact hit | 2 | 3,969 / 5,469 | 3,995 / 5,504 | 3,994 / 5,503 | 8.85 |
| Exact hit | 3 | 4,156 / 5,953 | 4,185 / 5,987 | 4,184 / 5,985 | 8.09 |
| Forced fallback | 1 | 4,688 / 6,515 | 4,735 / 6,557 | 3,058 / 5,957 | 7.45 |
| Forced fallback | 2 | 3,922 / 5,532 | 3,946 / 5,603 | 2,436 / 5,091 | 8.68 |
| Forced fallback | 3 | 4,110 / 5,891 | 4,152 / 5,941 | 2,797 / 5,299 | 8.17 |

All 450 streams completed with exact expected content and matching traces. Gateway CPU averaged 1.26–1.39 cores per run; sampled peak was 2.0 cores and 686 MiB. Client CPU averaged 0.02–0.05 cores per run; client peak CPU was not reliably captured. Sampled PostgreSQL and Redis peaks were 65.63 MiB / 3.94% CPU and 8.40 MiB / 3.48% CPU respectively; infrequent sampling can miss peaks. Miss-path `privacy_input` p95 was 1,906–2,140 ms and `stream_prefetch` p95 was 7,547–8,718 ms. These stage timings include waits and overlap; they do not prove a specific CPU bottleneck. Residual still includes gateway-side scheduling and downstream backpressure, while ingress before the middleware is excluded, so exact gateway-only acceptance remains unverified. A first separated-process measurement also recorded 450 complete streams, but its wrapper did not capture the exit status; both sets and sampled resources are retained in `benchmarks/`.

An experimental repeat used one privacy worker instead of the normal two, without disabling scanning. All 450 streams had the expected content; residual p95 was 8,297–8,515 ms for misses, 3,422–3,704 ms for hits and 4,079–4,781 ms for fallback. This was faster on this host and synthetic workload, but the residual remained far above the 50 ms target. It does not establish a safe general-purpose worker setting; the production default remains unchanged. The per-request evidence is `benchmarks/streaming-privacy-one-worker.json.gz`.

To reproduce the separated-client run on Windows, use **new disposable loopback-only** PostgreSQL and Redis instances, install the locked dependencies and provision the local embedding model. This script creates a test team and deletes that team's cache entries; never point it at a shared or production database. After setting the disposable connection URLs:

```powershell
$env:DATABASE_URL = 'postgresql+asyncpg://postgres:<disposable-password>@127.0.0.1:<port>/<disposable-db>'
$env:REDIS_URL = 'redis://127.0.0.1:<port>/0'
$env:LOCAL_EMBEDDING_PATH = (Resolve-Path '.codex-deps\models\all-MiniLM-L6-v2').Path
$env:HF_HUB_OFFLINE = '1'
$env:SYNTHETIC_BENCHMARK_CONFIRM = 'disposable-only'
$env:SYNTHETIC_BENCHMARK_OUTPUT = '<output-json-path>'
.venv-verify\Scripts\python.exe -m alembic upgrade head
.venv-verify\Scripts\python.exe -m scripts.configure_catalog --fx-inr-per-usd 92.3532 --fx-source 'RBI FBIL 21 December 2026 13:00 IST https://www.rbi.org.in/' --fx-version 1 --price-version 2 --effective-at '2026-12-21T07:30:00+00:00' --apply
.venv-verify\Scripts\python.exe -m scripts.benchmark_streaming
```

For the one-worker comparison only, set `SYNTHETIC_BENCHMARK_PRIVACY_WORKERS=1` before the benchmark command. This affects the synthetic benchmark application only, not the normal gateway.

Real-provider refund testing requires a separately reviewed runner, privacy review, explicit call and token limits, current pricing, and owner approval. Gemini investigation remains paused. The [deployment review](DEPLOYMENT_REVIEW.md) does not authorize paid calls or deployment.

The dashboard exposes sanitized trace metadata and provides safe error feedback for invalid server responses. The synthetic refund playground displays readable selected order and reason labels. Local UI tests cover these behaviors; full accessibility and live deployment verification remain open.

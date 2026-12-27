# Tomato AI architecture

The local gateway uses FastAPI, PostgreSQL, Redis, Alembic and HTTPX. Provider adapters use the native Anthropic and Gemini HTTP APIs and expose the OpenAI-compatible chat and SSE contracts. Keys belong to the gateway; tenant identity comes from a stored key digest.

The synthetic refund agent uses one process-local, privacy-rescanned conversation store scoped to the verified team, customer and session. It requests single-attempt gateway dispatch so uncertain sends are not replayed; refund confirmation remains a separate server-authorized action. Ledger attempts remain the accounting source of truth even if asynchronous trace projection is delayed. Review-only hosting files are described in [the deployment plan](deploy/DEPLOYMENT_PLAN.md); provider traffic and public release remain gated.

```mermaid
flowchart LR
  SDK[Client] --> GW[Authenticated gateway]
  Admin[Administrator] --> CP[Control plane]
  CP --> PG
  CP --> R
  Eval[Evaluation worker] --> GW
  GW --> R
  R --> Trace[Trace worker]
  Trace --> PG
  GW --> PG[(PostgreSQL: policies, prices, reservations, ledger)]
  GW --> R[(Redis: RPM, leases, breakers)]
  GW --> A[Anthropic adapter]
  GW --> G[Gemini adapter]
  A --> AN[Anthropic API]
  G --> GM[Gemini API]
```

## Routing and execution

Each request loads the team's versioned policy and filters enabled, allowed models by capability, context and output limits before ranking. Cheapest uses a conservative request-specific token estimate and the pinned price tier; fastest uses observed nonstream latency or stream time-to-first-token and labelled cold-start priors; best-quality uses a scoped approved score or labelled bootstrap order. A known disallowed model is rejected. An unknown model, including `auto`, uses the team policy.

The gateway owns a bounded attempt schedule, backoff and deadline. Redis coordinates provider and credential circuit breakers, one half-open probe, per-key RPM, and expiring global, team and provider leases. Request-local chaos excludes the named provider without recording a fictitious call or modifying shared health. An SSE response can fall back before its first meaningful event; after commitment an interruption ends the stream without a success marker or provider switch. No SDK retries are hidden under the gateway policy.

The effective policy and blocked-topic snapshot are read together and pinned for the lifetime of a request. When an explicit active-policy pointer exists, drafting another policy does not activate it. A legacy team with a null pointer uses its latest policy, as do the policy list and team summary; the stored pointer is unchanged. Promotion updates the pointer and team topic settings in one transaction. The gateway rereads PostgreSQL per request, so an invalidation notification is an optimization rather than the sole source of correctness.

Tool-call origins are stored per tenant with an expiry and pin follow-up history to the original provider and returned model. Unknown external tool histories disable fallback. Signed Anthropic thinking and Gemini reasoning state are rejected rather than invented or discarded. These restrictions and provider-specific state mean tool histories cannot generally be replayed to an arbitrary fallback provider.

## Privacy, schemas and cache

The application warms a local English Presidio analyzer at startup. Deterministic recognizers supplement it for phone, email, Aadhaar-format, PAN-format and common credential patterns. Request content, nested tool arguments and tool results are inspected before routing/provider work; protocol IDs and schema structure are preserved or rejected if they contain recognized sensitive values. Topic policy is checked before and after sanitization. Provider responses and tool arguments are sanitized before reaching clients. Scanner failure rejects requests. Privacy and embedding work use separate bounded CPU pools; cancelled work retains its pool slot until the underlying worker actually finishes. The analyzer is not a guarantee of complete detection; supported patterns, language coverage, false positives and negatives require ongoing review.

Ordinary streams retain a 512-character suffix while scanning to catch supported entities split across chunks. Short outputs can therefore arrive only when the stream finishes; this is an intentional latency/privacy trade-off and cannot guarantee detection of arbitrarily long or novel entities. Tool-call arguments are buffered, parsed and sanitized before emission. The gateway prefetches sanitized meaningful content before committing HTTP so a provider failure can still fall back before client-visible content; it never switches providers after commitment. Strict JSON-schema streams are buffered, validated, and emitted as SSE after completion. Unsupported schema references, regular-expression keywords and schema+tools combinations are rejected. Invalid output gets at most one separately budgeted repair within the overall three-attempt cap; a second validation failure returns 502.

Cache starts disabled per immutable team policy. It admits only a small explicit public FAQ list, requests with explicit temperature zero, and no sensitive detections, tool calls, private histories or chaos. Temperature zero is a conservative configuration requirement, not a guarantee of identical model output. PostgreSQL pgvector rows are scoped to team and a namespace containing policy version, selected model, request parameters, guard version and a hash of the local embedding model files. Exact and semantic matches check expiry; incoming and cached text pass privacy and topic policy. Cache hits get new response IDs and zero provider usage, while RPM and exhausted budgets still apply. Cache/embedding failures bypass the cache; privacy and financial dependencies fail closed. The default similarity threshold is 0.95 and is not a correctness guarantee. `scripts/cache_metrics.py` reports aggregate authenticated-request, eligible, hit and error counters; it does not contain request text.

## Financial safety

PostgreSQL is authoritative. Before each network attempt, a transaction locks global then team budget periods, reserves tokens and INR using immutable price/FX snapshots, and commits the possibly-sent state. The reservation uses the highest input-category and output rates among reachable lower price tiers. Successful provider-reported usage, including known cached-token categories, is settled once into the ledger using Decimal arithmetic; interrupted, missing or otherwise unpriceable usage remains held for audited reconciliation. Price-tier or reservation discrepancies block admission until reviewed. A recovery worker releases only provably unsent stale attempts and holds possibly-sent attempts; it never replays them. Financial or mandatory Redis admission dependency failures fail closed. Lease owners and bounded expirations handle cancellation and process loss.

Global environment budget limits initialize new monthly periods. For an existing period, each gateway request uses the lower of its configured global limits and the stored limits, including on cache hits. Increasing an environment limit does not raise an existing stored limit. Configuration must be consistent across all gateway instances; a stale instance can otherwise use its higher setting. Changes affect subsequent admissions, not attempts already reserved or sent. The private evaluation harness additionally requires existing stored caps to fit its approved ceiling.

The gateway snapshots all applicable price tiers in one repeatable-read database view before calling a provider. An attempt reserves using its estimated tier; if actual reported input is within that reservation tier, settlement uses the correct tier for the actual input from that original view and records it separately. An actual input beyond the reserved tier remains held for operator review. A schema repair chooses a suitable tier from the same pinned view and receives its own reservation. Backdated prices inserted after the request begins cannot change its settlement.

For a real catalog, a provider-returned model ID that does not match the requested native ID is held for reconciliation: the catalog does not yet have a verified alias-to-price mapping. This may conservatively block a valid provider alias, but avoids assigning an unverified price to a different model.

`scripts/configure_catalog.py` installs explicitly supplied, versioned pricing and exchange-rate snapshots; it does not fetch an exchange rate. `scripts/reconcile_finance.py` is a local operator tool with dry-run defaults. Its statement settlement requires an operator-provided amount and evidence reference; it does not retrieve provider invoices automatically. Redis-backed accounting pause and an active-lease barrier coordinate recovery across instances.

## Control plane, evaluation and tracing

The control plane has separate administrator credentials, scrypt password hashes and revocable, short-lived opaque bearer sessions. Team-scoped administrators and viewers are checked before accessing team resources; team gateway keys cannot authorize admin writes. Prompt content and synthetic evaluation cases pass local privacy checks before storage. Templates and versions are immutable; promotion changes a scoped pointer. Gateway prompt references resolve against the authenticated team and are rendered before privacy scanning. Requests using registered prompts bypass caching until prompt-version cache namespacing is implemented.

### Optional read-only MCP analytics

The MCP service is a separate ASGI process using the official MCP Python SDK and Streamable HTTP. It has one read-only tool, `get_top_spending_team_yesterday`, and a fixed parameterized aggregate over the durable usage ledger. Separate `mcp_read_tokens` store a SHA-256 digest, optional team scope, issuer, label, expiry and revocation time. Only a global control-plane administrator can issue or revoke them; a null token team scope means all-team access. Each HTTP request checks the token in PostgreSQL, so revocation is immediate and authorization scope comes only from the credential. The tool accepts no scope arguments. Team-scoped tokens see only their own team; global tokens may compare all teams. The service uses a dedicated `MCP_DATABASE_URL` role with SELECT only on its four required tables, rather than the control-plane writer credential.

Spend means settled `usage_ledger.charge_inr`, filtered by `usage_attempts.created_at`. Yesterday uses `Asia/Kolkata` local midnights converted to a UTC half-open interval. Unsettled reservations (`PREPARED`, `POSSIBLY_SENT`, `UNKNOWN`) appear as separate count and reserved amount, never as settled spend. The MCP process reads the existing database and makes no provider calls. It is not deployed or exposed by current ingress.

Evaluation-purpose credentials are marked in the database rather than by a caller-controlled header. The gateway requires an explicit eligible model, bypasses cache and cross-model fallback, permits one upstream attempt, and applies separate service capacity limits. A worker claims each result durably before sending and marks stale in-flight cases interrupted instead of replaying a possibly paid request. Results retain score, timing and ledger-backed cost when available, never raw provider responses. Redis notifications are wake-ups; durable database polling recovers missed notifications. Shadow-purpose credentials receive the same cache/fallback restrictions, but there is no shadow worker yet.

Evaluation cases record the actual generation settings selected from catalog capabilities. For example, a model that does not support a temperature parameter uses its provider default; comparisons disclose that difference. The disabled private evaluation harness verifies the fixed dataset, prompt versions, run bindings, model IDs, budget configuration and call ceiling before starting a loopback gateway. It requests provider token-count estimates before each generation; those estimates can differ from billed usage, so they are not an absolute financial guarantee. The normal real-traffic gate remains closed and running the harness requires separate owner approval.

Gateway trace events enter a bounded in-process queue and are published asynchronously to a size-limited Redis stream. When the stream is full, new trace events are dropped instead of deleting pending events. The trace worker commits an idempotent, metadata-only PostgreSQL projection before acknowledging an event; abandoned messages can be reclaimed, malformed events reach a payload-free dead-letter stream, and retention avoids pending entries. Tracing is best-effort and does not determine financial settlement. A trace's attempts and cost are read from the authoritative ledger. Queue overflow and uncertain publish failures are counted on a best-effort basis; counters can be lost in a process crash during an outage. Current metrics include request latency, available TTFT, error/cache/fallback counts and ledger spend. The residual timing subtracts time awaited in the upstream HTTP client from elapsed request time; it includes downstream backpressure and excludes some HTTP-client processing. It is not a precise gateway-only benchmark. Full span coverage and the separately specified load benchmark remain open.

For new requests, each financial attempt persists its team-scoped session reference independently of trace delivery. Synthetic sessions bind the same reference to the configured gateway-key team; confirmed refunds are joined through that binding, never inferred from model responses. Session totals include only recorded data and can omit requests with neither a retained trace nor a provider attempt. Any known cost-per-refund figure is a session average, potentially incomplete and not necessarily caused by the refund. Older synthetic sessions without a verified team binding are not attributed retroactively.

## Synthetic refund foundation

The refund playground stores synthetic customers, orders, opaque session-token digests, proposals and refunds in PostgreSQL. It supports paid cancellations and full refunds for reported damage within seven days of delivery, using integer paise. A proposal is bound to the session, order, amount, reason and expiry; confirmation rechecks ownership, eligibility and amount under a row lock. A unique order constraint and transaction prevent duplicate refunds, while repeat confirmation of the same approved proposal returns the existing result. No partial refunds are implemented.

Demo customers are provisioned explicitly with hashed passwords; login is rate-limited and issues a one-hour opaque bearer session that can be revoked at logout. The same-origin UI keeps the token in memory. The API derives customer identity from the session, and a trusted user action selects the order, reason and proposal request. The bounded OpenAI SDK tool loop calls only the configured gateway, exposes read-only order and eligibility tools, limits calls per session and disables SDK retries. The selected order ID stays server-side; the model receives a fixed selection label to avoid scanner false positives. An LLM cannot invoke confirmation or create a refund. Proposal hashes are integrity bindings, not signatures or authorization. Chat history is not persisted across requests, and model-generated text is not authoritative. This synthetic-only service remains unapproved for public deployment; the normal gateway still blocks real-provider dispatch.

## Deployment boundary

General real-provider chat and production readiness remain disabled pending verification and owner review of the privacy controls. The local tests inject deterministic HTTP transports. An owner-approved, bounded synthetic-prompt smoke injected real network transports into a loopback-only application and verified both forced-fallback directions; this was not a public deployment. No hosted CI or public release is claimed. See [README.md](README.md) and [AI_USAGE_LOG.md](AI_USAGE_LOG.md) for verification and status.

Day 3 privacy and cache controls have local synthetic test evidence, but their limitations require architectural review before enabling general traffic. In particular, detection cannot guarantee all sensitive content is found; semantic caching is limited to a small public FAQ allowlist. Evaluation and shadow credentials bypass the cache in gateway tests; a future shadow worker must use the shadow credential path and retain that bypass.

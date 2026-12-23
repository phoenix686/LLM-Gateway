# Tomato AI architecture

The local gateway uses FastAPI, PostgreSQL, Redis, Alembic and HTTPX. Provider adapters use the native Anthropic and Gemini HTTP APIs and expose the OpenAI-compatible chat and SSE contracts. Keys belong to the gateway; tenant identity comes from a stored key digest.

```mermaid
flowchart LR
  SDK[Client] --> GW[Authenticated gateway]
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

Tool-call origins are stored per tenant with an expiry and pin follow-up history to the original provider and returned model. Unknown external tool histories disable fallback. Signed Anthropic thinking and Gemini reasoning state are rejected rather than invented or discarded. These restrictions and provider-specific state mean tool histories cannot generally be replayed to an arbitrary fallback provider.

## Privacy, schemas and cache

The application warms a local English Presidio analyzer at startup. Deterministic recognizers supplement it for phone, email, Aadhaar-format, PAN-format and common credential patterns. Request content, nested tool arguments and tool results are inspected before routing/provider work; protocol IDs and schema structure are preserved or rejected if they contain recognized sensitive values. Topic policy is checked before and after sanitization. Provider responses and tool arguments are sanitized before reaching clients. Scanner failure rejects requests. Privacy and embedding work use separate bounded CPU pools; cancelled work retains its pool slot until the underlying worker actually finishes. The analyzer is not a guarantee of complete detection; supported patterns, language coverage, false positives and negatives require ongoing review.

Ordinary streams retain a 512-character suffix while scanning to catch supported entities split across chunks. Short outputs can therefore arrive only when the stream finishes; this is an intentional latency/privacy trade-off and cannot guarantee detection of arbitrarily long or novel entities. Tool-call arguments are buffered, parsed and sanitized before emission. The gateway prefetches sanitized meaningful content before committing HTTP so a provider failure can still fall back before client-visible content; it never switches providers after commitment. Strict JSON-schema streams are buffered, validated, and emitted as SSE after completion. Unsupported schema references, regular-expression keywords and schema+tools combinations are rejected. Invalid output gets at most one separately budgeted repair within the overall three-attempt cap; a second validation failure returns 502.

Cache starts disabled per immutable team policy. It admits only a small explicit public FAQ list, requests with explicit temperature zero, and no sensitive detections, tool calls, private histories or chaos. Temperature zero is a conservative configuration requirement, not a guarantee of identical model output. PostgreSQL pgvector rows are scoped to team and a namespace containing policy version, selected model, request parameters, guard version and a hash of the local embedding model files. Exact and semantic matches check expiry; incoming and cached text pass privacy and topic policy. Cache hits get new response IDs and zero provider usage, while RPM and exhausted budgets still apply. Cache/embedding failures bypass the cache; privacy and financial dependencies fail closed. The default similarity threshold is 0.95 and is not a correctness guarantee. `scripts/cache_metrics.py` reports aggregate authenticated-request, eligible, hit and error counters; it does not contain request text.

## Financial safety

PostgreSQL is authoritative. Before each network attempt, a transaction locks global then team budget periods, reserves tokens and INR using immutable price/FX snapshots, and commits the possibly-sent state. The reservation uses the highest input-category and output rates among reachable lower price tiers. Successful provider-reported usage, including known cached-token categories, is settled once into the ledger using Decimal arithmetic; interrupted, missing or otherwise unpriceable usage remains held for audited reconciliation. Price-tier or reservation discrepancies block admission until reviewed. A recovery worker releases only provably unsent stale attempts and holds possibly-sent attempts; it never replays them. Financial or mandatory Redis admission dependency failures fail closed. Lease owners and bounded expirations handle cancellation and process loss.

The gateway snapshots all applicable price tiers in one repeatable-read database view before calling a provider. An attempt reserves using its estimated tier; if actual reported input is within that reservation tier, settlement uses the correct tier for the actual input from that original view and records it separately. An actual input beyond the reserved tier remains held for operator review. A schema repair chooses a suitable tier from the same pinned view and receives its own reservation. Backdated prices inserted after the request begins cannot change its settlement.

For a real catalog, a provider-returned model ID that does not match the requested native ID is held for reconciliation: the catalog does not yet have a verified alias-to-price mapping. This may conservatively block a valid provider alias, but avoids assigning an unverified price to a different model.

`scripts/configure_catalog.py` installs explicitly supplied, versioned pricing and exchange-rate snapshots; it does not fetch an exchange rate. `scripts/reconcile_finance.py` is a local operator tool with dry-run defaults. Its statement settlement requires an operator-provided amount and evidence reference; it does not retrieve provider invoices automatically. Redis-backed accounting pause and an active-lease barrier coordinate recovery across instances.

## Deployment boundary

General real-provider chat and production readiness remain disabled until mandatory privacy controls are implemented. The local tests inject deterministic HTTP transports. An owner-approved, bounded synthetic-prompt smoke injected real network transports into a loopback-only application and verified both forced-fallback directions; this was not a public deployment. No hosted CI or public release is claimed. See [README.md](README.md) and [AI_USAGE_LOG.md](AI_USAGE_LOG.md) for verification and status.

Day 3 privacy and cache controls have local synthetic test evidence, but their limitations require architectural review before enabling general traffic. In particular, detection cannot guarantee all sensitive content is found; semantic caching is limited to a small public FAQ allowlist; future evaluation and shadow workers must bypass the cache before those paths are enabled.

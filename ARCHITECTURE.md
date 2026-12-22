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

## Financial safety

PostgreSQL is authoritative. Before each network attempt, a transaction locks global then team budget periods, reserves tokens and INR using immutable price/FX snapshots, and commits the possibly-sent state. The reservation uses the highest configured input-category rate. Successful provider-reported usage, including known cached-token categories, is settled once into the ledger using Decimal arithmetic; interrupted, missing or otherwise unpriceable usage remains held for audited reconciliation. Price-tier or reservation discrepancies block admission until reviewed. A recovery worker releases only provably unsent stale attempts and holds possibly-sent attempts; it never replays them. Financial or mandatory Redis admission dependency failures fail closed. Lease owners and bounded expirations handle cancellation and process loss.

`scripts/configure_catalog.py` installs explicitly supplied, versioned pricing and exchange-rate snapshots; it does not fetch an exchange rate. `scripts/reconcile_finance.py` is a local operator tool with dry-run defaults. Its statement settlement requires an operator-provided amount and evidence reference; it does not retrieve provider invoices automatically. Redis-backed accounting pause and an active-lease barrier coordinate recovery across instances.

## Deployment boundary

General real-provider chat and production readiness remain disabled until mandatory privacy controls are implemented. The local tests inject deterministic HTTP transports. An owner-approved, bounded synthetic-prompt smoke injected real network transports into a loopback-only application and verified both forced-fallback directions; this was not a public deployment. No hosted CI or public release is claimed. See [README.md](README.md) and [AI_USAGE_LOG.md](AI_USAGE_LOG.md) for verification and status.

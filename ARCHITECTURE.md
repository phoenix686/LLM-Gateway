# Tomato AI architecture

The implemented Day 1 gateway uses FastAPI, SQLAlchemy/Alembic, PostgreSQL, Redis and HTTPX.

```mermaid
flowchart LR
  SDK[OpenAI SDK] --> GW[FastAPI gateway]
  GW --> PG[(PostgreSQL: teams, keys, model catalog, policies)]
  GW --> R[(Redis: eval issuance limiter)]
  GW --> A[Anthropic adapter]
  GW --> G[Gemini adapter]
  A --> AN[Anthropic Messages API]
  G --> GM[Gemini GenerateContent API]
```

The application resolves bearer key digests from PostgreSQL for every chat. It selects an explicitly known enabled model or the authenticated team's temporary primary model for an unknown name. It validates the DTO, body bounds and basic model capabilities before calling an adapter. The adapters translate native chat and tool messages into the OpenAI-compatible schema, and stream normalized events incrementally. The gateway waits for a meaningful initial event before committing SSE and stops with a safe error after a committed stream fails. Each response gets a new request identifier. Clients close their lifespan-managed DB, Redis and HTTP pools at shutdown.

The default registry reads key/model configuration from the gateway process environment. Credentials are never stored with model catalog rows. When a key exists and no model is explicitly configured, its default model is the verified low-cost model. For normal real traffic chat admission deliberately fails closed until mandatory privacy and durable accounting controls are implemented. The approved real integration uses a dedicated loopback application with a bounded network transport and only synthetic prompts. The local dependency-injection tests use isolated HTTP fixtures.

The model catalog supports enabled/capability checks and a temporary primary selection per team. Full policy ranking, retry/fallback, durable budget enforcement, privacy enforcement and observability are later milestones. Signed Gemini reasoning state is rejected; the tested 2.5 Flash-Lite model provided no required signature. Generalized signed conversation replay needs tenant-scoped state handling before supporting those modes. The approved Haiku 5.5 text/tool path disables adaptive thinking. Production deployment and public acceptance remain pending.

See [README.md](README.md) for the verified milestone and remaining acceptance gates.

# Tomato AI gateway

**Synthetic data only.** Do not submit real customer information. The scanner cannot guarantee that it detects every sensitive value, and gateway budgets are not guaranteed provider invoice caps.

- **Live dashboard:** [Open the control plane](https://control.35.208.67.190.sslip.io/admin)
- **Refund demo:** [Open the refund playground](https://refund.35.208.67.190.sslip.io/playground)
- **Gateway base URL:** `https://gateway.35.208.67.190.sslip.io/v1` (OpenAI-compatible chat completions, including streaming and tool calls)
- **Evaluator hooks:** [`GET /api/eval/providers`](https://gateway.35.208.67.190.sslip.io/api/eval/providers) and `POST https://gateway.35.208.67.190.sslip.io/api/eval/team`
- **MCP:** `https://mcp.35.208.67.190.sslip.io/mcp` (read-only spend analytics; requires a scoped bearer token)

The gateway uses Anthropic and Groq for the active demo. Gemini remains available in historical compatibility and accounting tests, not the active provider catalog. Evaluators can obtain a gateway key through the evaluator team hook. The dashboard and refund playground require separate logins; the submission form has no private credentials field, and a self-service reviewer login has not been verified. Ask the owner for approved reviewer access. Never use provider keys as gateway or dashboard credentials.

## Feature status

| Feature | Status | What has been verified or remains |
| --- | --- | --- |
| Gateway and evaluator hooks | Live endpoints; access flow partial | Provider catalog returns Anthropic and Groq. Team creation and an OpenAI SDK `auto` chat succeeded through the deployed application. A fresh logged-out evaluator team-creation and chat journey has not been demonstrated. |
| Streaming and tools | Provider checks passed; refund path partial | Bounded Anthropic and Groq streams, tool calls, tool-result follow-ups and forced fallback in both directions succeeded in the recorded live checks. A refund-agent provider request later failed with a recorded uncertain attempt; see the incident notes. |
| Routing and fallback | Live checks passed | The recorded bounded checks forced fallback in both directions. These checks do not establish general availability or provider SLA. |
| Limits and accounting | Configured; reconciliation open | Gateway caps are ₹50 global and ₹10 per evaluator team. Five historical `UNKNOWN` reservations remain held; their estimates are not confirmed charges. |
| Privacy and cache | Limited | Scanner and rate limits are enabled for the demo. The semantic cache is restricted to eligible requests; its correctness and scanner coverage are not guarantees. |
| Prompts and evaluations | Partial live evidence | A small four-result synthetic run completed across Anthropic and Groq. A full v1/v2 comparison has not been completed. Thirty cases is our planned dataset size, not a requirement of the brief. |
| Tracing and dashboard | Available; refund-session inspection partial | Team-scoped traces, metadata and ledger accounting are available. The dashboard includes **View** for trace details and **Inspect session** for linked session activity. Projection is best effort; the recorded refund session was not visually verified in the dashboard. |
| Refund demo | Synthetic approval verified | A synthetic proposal and explicit approval completed using a mock refund mutation; no real payment occurred. Reviewer login delivery is still unresolved. |
| MCP analytics | Service deployed; reviewer flow incomplete | The HTTPS route rejects missing and invalid tokens, and an authenticated internal scoped call returned synthetic ledger data. The public authenticated MCP SDK journey and dashboard card after the latest fix have not been demonstrated; reviewers do not yet have a self-service scoped token. |
| Deployment | Live demo, availability not guaranteed | Services run on a Google Cloud VM. Trial credits and VM availability must be monitored; availability through 31 January has not been guaranteed. |

### Concurrency evidence

A local synthetic benchmark exercised 50 simultaneous streams per run across cache-miss, exact-hit and forced-fallback scenarios. The recorded repeat completed 450/450 streams with expected content and matching traces. It used a deterministic in-process provider stub, not Anthropic or Groq, and does not prove live-provider capacity or the gateway-only 50 ms latency target. Full measurements and host details are in [docs/status.md](docs/status.md).

Detailed test results, historical failures and benchmark tables are in [docs/status.md](docs/status.md). Architecture and trade-offs are in [ARCHITECTURE.md](ARCHITECTURE.md); AI assistance is recorded in [AI_USAGE_LOG.md](AI_USAGE_LOG.md).

## Evaluator gateway example

With Python 3.11 and the `openai` package, create a synthetic team, then send a request through the gateway:

```python
import requests
from openai import OpenAI

base = "https://gateway.35.208.67.190.sslip.io"
response = requests.post(base + "/api/eval/team", json={}, timeout=10)
response.raise_for_status()
key = response.json()["api_key"]  # Store privately; this grants access to the new team.
client = OpenAI(base_url=base + "/v1", api_key=key, max_retries=0)
result = client.chat.completions.create(
    model="auto", messages=[{"role": "user", "content": "Hello from a synthetic demo."}],
    max_tokens=32,
)
print(result.choices[0].message.content)
```

`GET /api/eval/providers` returns the provider names accepted by the `X-Tomato-Chaos: fail-provider=<name>` header when the hook is enabled. Unknown model names including `auto` are resolved by the team's policy. The gateway owns provider credentials. The hooks and SDK example may incur provider charges within gateway controls; actual provider invoices can differ.

## Dashboard guide

Sign in to the [control plane](https://control.35.208.67.190.sslip.io/admin). **Team scope** at the top selects the team whose data is shown; global administrators can change teams and use the page arrows. The time selector changes the window for charts and traces. **Refresh** reloads dashboard data, and **Sign out** ends the control session.

### Overview

- **Requests**, **Settled spend**, **Error rate** and **p95 latency** summarize the selected team's window. Spend is from settled ledger charges; latency is in milliseconds.
- **MCP spend insight** is currently limited to the synthetic demo team. Its refresh button requests the previous calendar day's settled spend in India time; unsettled reservations are excluded. The underlying MCP service supports team-scoped tokens, but the Overview card currently uses the synthetic team's private token. The dashboard display after the latest service fix has not been confirmed.
- **Requests over time** and **Error rate** show intervals. Selecting an interval narrows the trace window; **View chart data** exposes the values in text.
- **Models at a glance** shows request counts by requested model; expand **Settled spend by actual model** to view ledger charges by the model that ran. These use different time bases.
- **Gateway health** summarizes the selected team. Expand **Provider health** for gateway-wide provider state. A global administrator can expand **Trace pipeline** for reported projection health. **View all metrics** exposes the underlying summary.

### Traces and refund session inspection

Select the team that owns the request, open **Traces**, and use the filters: HTTP status, provider (including historical Gemini), cache state, requested model and session reference. Click **Apply filters**. The table shows request ID, HTTP status, requested model, latency and start time; choose **View** to inspect a row. The selected trace shows status, outcome, model, latency, timing stages, provider attempts, token counts and known charges. Expand **View trace metadata** for the recorded metadata. Traces are intended to contain sanitized metadata, not raw conversation content; the scanner has limitations.

For a refund scenario, choose the refund demo's team, find one of its requests, click **View**, then **Inspect session** if a session reference is present. Alternatively enter the 64-character session reference in the filter and click **Inspect session**. The session view shows recorded requests and traces, missing trace projections, attempts, unsettled accounting, known ledger cost, confirmed synthetic refunds and any available session-average cost per refund. A successful model response alone does not prove a refund occurred; missing projections and unknown usage can make totals incomplete. The synthetic approval and its database traces/cost were verified, but the corresponding session was not visually confirmed in the dashboard.

### Configuration, prompts and evaluations

**Configuration** contains team details, monthly INR/token and per-minute limits, team enablement and creation, team API keys and revocation, versioned routing policies, models and model prices. Administrators can edit permitted settings; team viewers have read-only access. **MCP access** is available to global administrators for creating a synthetic-demo-scoped token and revoking MCP tokens. Secrets are displayed once. The current Overview MCP card is synthetic-team-only, even though the underlying MCP service supports team-scoped credentials.

**Prompts** lists templates and versions. Select a prompt and version to inspect it; administrators can create templates or versions, configure variable schemas, promote a version and select versions for evaluation.

**Evaluations** supports synthetic datasets: enter a category, message, optional variable and expected output, use **Add case** or **Remove last case**, and inspect advanced JSON if needed. A run selects a dataset, two prompt versions and two models; each case runs four combinations. Creating a run does not itself start the separately configured worker. Select a run to inspect status, result scores, cost and usage source. Eligible results can be approved for an appropriately scoped task by an administrator. Dataset contents should be synthetic.

### Refund playground

Open **Refund Agent** from the dashboard or use the direct link. Sign in with a separately provisioned demo login. Select an order and a reason, enter a message, and select **Request a refund proposal** when asking for one. Review the amount and expiry, then explicitly approve or deny. Only synthetic full refunds for eligible damaged or cancelled orders are supported; the model cannot execute a refund by itself. **New conversation** clears the bounded process-local conversation context. Login and reviewer access remain separate from gateway keys.

## MCP connection

The endpoint exposes only `get_top_spending_team_yesterday`. It uses a revocable bearer token and a read-only database role. Team-scoped tokens cannot request another team's data; a separate global token is privileged and must stay private. Missing and invalid-token rejection and an authenticated internal scoped call are recorded. A reviewer-facing token distribution and public official MCP SDK initialize/list/call test are still needed before calling MCP a usable reviewer feature. The Overview card's internal token is stored privately in the control service configuration.

## Local setup

Use Python 3.11, Docker and the configuration in [.env.example](.env.example). Supply provider keys and login secrets privately; never commit `.env`.

```powershell
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.lock
$env:POSTGRES_PASSWORD = 'synthetic-local-only'
docker compose up -d --wait
$env:DATABASE_URL = 'postgresql+asyncpg://tomato:synthetic-local-only@127.0.0.1:15432/tomato'
$env:REDIS_URL = 'redis://127.0.0.1:16379/0'
.venv/Scripts/python -m alembic upgrade head
.venv/Scripts/python -m uvicorn apps.gateway.main:app --host 127.0.0.1 --port 8000 --no-access-log
```

Provision the separate control-plane administrator with `python -m scripts.provision_control_admin` using the private environment variables described in `.env.example`; start the control app with `python -m uvicorn apps.control.main:app --host 127.0.0.1 --port 8001 --no-access-log`. Provision a separate synthetic refund customer using the repository's refund setup scripts. Local passwords in the example above are for a disposable database only. See [docs/status.md](docs/status.md) for test prerequisites and actual results.

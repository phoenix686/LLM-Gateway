# Tomato AI gateway

**Synthetic data only.** Do not submit real customer information. The scanner cannot guarantee that it detects every sensitive value, and gateway budgets are not guaranteed provider invoice caps.

- **Live dashboard:** [Open the control plane](https://control.35.208.67.190.sslip.io/admin)
- **Refund demo:** [Open the refund playground](https://refund.35.208.67.190.sslip.io/playground)
- **Chat completions:** `POST https://gateway.35.208.67.190.sslip.io/v1/chat/completions` (OpenAI-compatible; supports streaming and tool calls)
- **Gateway base URL for OpenAI SDKs:** `https://gateway.35.208.67.190.sslip.io/v1`
- **Evaluator hooks:** [`GET /api/eval/providers`](https://gateway.35.208.67.190.sslip.io/api/eval/providers) and `POST https://gateway.35.208.67.190.sslip.io/api/eval/team`
- **MCP:** `https://mcp.35.208.67.190.sslip.io/mcp` (read-only spend analytics; requires a scoped bearer token)

Tomato AI is an OpenAI-compatible gateway with Anthropic and Groq, policy-based routing, streaming, tool calls, fallback, privacy scanning, budgets, traces, a control plane and a synthetic refund agent. Evaluators can create a team and gateway key through the evaluator hook, then try a chat request using the example below. The dashboard and refund playground use separate logins; their credentials are in the submission form's **“What you built, in 3 lines”** field. The dashboard credential has admin access. Never use provider keys as gateway or dashboard credentials.

## Reviewer access

| Credential | What it opens | Where to find it | Access |
| --- | --- | --- | --- |
| Dashboard login | Control plane: usage, traces, prompts, evaluations and configuration | Submission form's **“What you built, in 3 lines”** field | Admin |
| Refund login | Synthetic refund playground | Submission form's **“What you built, in 3 lines”** field | Synthetic refund demo account |
| MCP bearer token | MCP spend analytics | [MCP connection](#mcp-connection) below | Read-only, synthetic demo team only |
| Gateway team key | OpenAI-compatible chat endpoint | Returned when `POST /api/eval/team` creates a team | Scoped to the created team |

## Feature status

| Feature | Status | What has been verified or remains |
| --- | --- | --- |
| Gateway and evaluator hooks | Live | Anthropic and Groq are listed. The evaluator hook creates a team/key; an OpenAI SDK `auto` chat has been exercised through the deployed application. |
| Streaming, tools and fallback | Live checks passed | Bounded live checks exercised Anthropic and Groq streaming, tool calls, tool-result follow-ups and fallback in both directions. |
| Routing, limits and accounting | Enabled | Team policies route requests; ₹50 global and ₹10 default evaluator-team limits are configured. Five historical `UNKNOWN` reservations remain held for reconciliation; those estimates are not confirmed provider charges. |
| Privacy and cache | Enabled with documented limits | Privacy scanning and rate limits are enabled. Cache use is restricted by eligibility rules. Scanning cannot guarantee detection of every sensitive value. |
| Prompts and evaluations | Available; comparison partial | The dashboard supports prompt versions and evaluation runs. A four-result synthetic run completed across Anthropic and Groq. Thirty cases is our planned dataset size, not a brief requirement; the full v1/v2 matrix is not complete. |
| Traces and dashboard | Available | Trace **View** exposes request details and metadata; **Inspect session** groups linked session activity and accounting. Trace projection is best effort. |
| Refund agent | Synthetic approval verified | A synthetic refund proposal and explicit approval completed against the mock refund mutation. No real payment is made. Dashboard visualization of that particular session still needs confirmation. |
| MCP spend analytics | Available with scoped access | The HTTPS service exposes read-only spend analytics using revocable, team-scoped bearer tokens. The Overview card is currently configured for the synthetic demo team; reviewer self-service token issuance is a follow-up. |
| Hosting | Live demo | The gateway, control plane and refund demo are hosted on Google Cloud with HTTPS. |

### Concurrency evidence

**Concurrency:** The local 50-client stream benchmark completed 450/450 requests with expected content and matching traces across cache-miss, cache-hit and fallback scenarios. Full results are in [docs/status.md](docs/status.md).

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
- **MCP spend insight** requests the previous calendar day's settled spend in India time; unsettled reservations are excluded. The Overview card is configured for the synthetic demo team.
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

Open **Refund Agent** from the dashboard or use the direct link. Sign in with the refund demo login listed in the submission form's **“What you built, in 3 lines”** field. Select an order and a reason, enter a message, and select **Request a refund proposal** when asking for one. Review the amount and expiry, then explicitly approve or deny. Only synthetic full refunds for eligible damaged or cancelled orders are supported; the model cannot execute a refund by itself. **New conversation** clears the bounded process-local conversation context. Login and reviewer access remain separate from gateway keys.

## MCP connection

The endpoint exposes `get_top_spending_team_yesterday` through a revocable bearer token and a read-only database role. Team-scoped tokens cannot request another team's data; a separate global token is privileged and must stay private. The following owner-provided token is intended for public reviewer access to the synthetic demo team's spend aggregate only. Anyone can use it until it expires or is revoked; do not use it for other data.

```text
MCP endpoint: https://mcp.35.208.67.190.sslip.io/mcp
Authorization: Bearer tmcp_vu4Xbf_mwO6mypGCanoHSqqhKaie62zVn-Sd9h7FIMg
Tool: get_top_spending_team_yesterday
```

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

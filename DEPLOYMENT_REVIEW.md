# Deployment proposal for owner review

**Planning only: no hosting, spending, privacy or deployment approval is implied.**
Do not expose the services or run paid tests until the owner approves the
specific scope. The playground must remain synthetic-only.

## Decisions before provisioning

- Choose the hosting provider, region, account, owner, on-call contact, spending
  ceiling, alert thresholds and end date. Obtain actual hosting, storage,
  bandwidth, backup and provider-price estimates; none is approved here.
- Approve data classification and provider retention settings, data-processing
  agreements, credential access, trace/metadata access, log and backup
  retention, deletion, incident response and escalation. The local English
  scanner has false positives and false negatives and is not a privacy guarantee.
- Approve a restricted-origin HTTPS ingress and trusted proxy configuration.
  Keep PostgreSQL, Redis, gateway internal endpoints and workers on private
  networks with separate scoped identities. Use managed secrets, rotation and
  revocation; never ship credentials in images, logs or URLs.
- Choose persistent PostgreSQL and Redis capacity and durability, encrypted
  backups, recovery objectives and restore ownership. Test restoration into an
  isolated environment before relying on backups. Decide how uncertain
  reservations and interrupted requests are investigated after recovery.
- Define a scoped, time-limited synthetic demo account and provisioning and
  revocation procedure. Do not share administrator or provider credentials with
  reviewers; provide reviewer instructions only after access and privacy
  controls are approved.

## Gated rollout

1. On the final approved revision, obtain a clean Linux build, hosted CI,
   migration and restart evidence. Validate limits, budgets and hooks against
   isolated synthetic dependencies. Do not automatically replay partial or
   uncertain evaluation runs.
2. Verify liveness and readiness, TLS, origins, proxy timeouts and unbuffered SSE;
   verify worker restarts, bounded queues, trace loss alerts, unknown-cost
   reconciliation and durable financial settlement. Assign alert and incident
   ownership before any traffic.
3. Obtain explicit owner privacy, operational, hosting and deployment approval.
   Paid provider tests additionally require separately approved model, call,
   token and spending limits. Gemini investigation remains paused.
4. Only after approval, deploy with minimum access and budgets, then test from an
   external/incognito client: reviewer login, tenant isolation, key issue and
   revocation, evaluator hooks, health/readiness, official SDK/SSE behavior and
   the synthetic refund flow. Record failures as well as successes.
5. Monitor availability through the required submission deadline. Document
   rollback, revocation, data cleanup and escalation; rollback must not discard
   ledger records or replay potentially sent requests.

## Evidence still missing

Final-revision hosted CI and a fresh uncached image, independent accessibility
and external-client checks, backup/restore, live operations and separately
approved provider/evaluation runs are not established by this proposal. The
specified gateway-only 50-client latency target also remains unverified.

## Synthetic demo login preparation

The existing `scripts.provision_refund_demo` provisions a synthetic customer and
orders from operator-provided environment values; it does not print the password.
The playground issues one-hour session tokens and supports logout. These are
local-only mechanics, not an approved public reviewer account: the provisioner
does not enforce an account expiration or an automatic end-of-demo revocation,
and operator access, distribution, cleanup and monitoring are not decided.
Before a public demo, approve and implement or operationally enforce a
time-limited identity, private credential delivery, revocation of active
sessions, data cleanup and a named owner; verify them on the actual deployment.
Do not use a shared administrative or provider credential as a demo login.

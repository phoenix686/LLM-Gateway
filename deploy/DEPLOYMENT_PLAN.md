# Review-only deployment plan through 31 January 2027

No resource has been created and this plan is not deployment authorization.
`compose.review.yml` is an incomplete, loopback-only preparation template, not a
production-ready release configuration. It is not validated as a live stack.
Do not start it on a public host until the missing controls below are reviewed.
`compose.ingress.review.yml` provides an opt-in Caddy service and persists TLS
state; it opens ports 80 and 443 when the ingress profile is enabled. Three DNS
names, firewall restrictions and certificate issuance must be verified first.
Do not enable this override on an internet-facing machine during mock tests.
For a reserved public IPv4 address, `python deploy/sslip_hosts.py <public-ip>`
prints the three sslip.io hostnames. These names depend on the public DNS service
and the assigned IP; validate each DNS answer and certificate on the actual VM.
The script does not reserve an IP, create DNS records, or provision anything.

## Proposed simple setup

One owner-managed Linux virtual machine with Docker Compose runs the gateway,
control UI/API, one refund process, trace worker, PostgreSQL with pgvector and
Redis. An explicitly enabled, bounded evaluation worker is separate and off by
default. The database and Redis have persistent named volumes and no published
ports. Only gateway, control and refund ports bind to loopback. A separate HTTPS
reverse proxy and firewall are required before external use; neither is supplied
or enabled here. `Caddyfile.review` sketches separate hostnames and disables
proxy buffering for gateway streams; it has not been exercised with TLS or
public traffic. This is a single point of failure and places database
administration, patching, backups and recovery on the owner/operator. One refund
process is necessary for the approved in-memory conversation design.

The review template specifies a gateway global budget of INR 50 and an
evaluator-team default of INR 10 per configured accounting period. Evaluator
hooks remain disabled in this template until public access is reviewed. These
values are not a provider invoice cap; uncertain and unpriced usage requires
reconciliation. Provider account billing and retention remain unverified.

Starting sizing suggestion, not verified capacity: DigitalOcean Basic bundled
Droplet, 4 shared vCPU / 8 GiB RAM / 160 GiB disk, listed at $48/month. Weekly
VM backups are listed at 20% of Droplet cost (~$9.60/month). From 26 December
through 31 January, a conservative two monthly caps for VM plus weekly backup
are ~$115.20, before taxes, bandwidth excess, snapshots, domain, support,
provider API charges and any extra services. Actual amount depends on creation
and destruction time and account pricing. Confirm checkout before approval.
The smaller 2 vCPU / 4 GiB option is $24/month but has not been shown adequate
for the multiple scanner processes, local embeddings and workers. Even the 8 GiB
option and the 50-client latency requirement remain unverified on that host.
Spend alerts are notifications, not a hard VM spending cap. A powered-off
Droplet can continue to accrue charges until destroyed; arrange a calendar
reminder and explicit shutdown/retention decision with the owner.

Sources checked 26 Dec 2026: https://www.digitalocean.com/pricing/droplets ,
https://docs.digitalocean.com/platform/billing/spend-alerts/ and
https://docs.digitalocean.com/products/droplets/details/pricing/ .

## Owner decisions and access before creating anything

1. Approve provider, region, machine size, start/end dates, two-month cost
   estimate, backups, DNS/domain and a total hosting budget plus contingency.
   Name the operator/on-call contact and decide who can stop charges.
2. Supply account access using the hosting provider's least-privilege access
   process, plus domain/DNS access and an SSH public key. Never send passwords
   or private keys in chat. Approve retention, incident response and data access.
3. Privately provision unique PostgreSQL, admin, synthetic demo and scoped
   gateway credentials; provider keys belong only in the gateway. Establish
   provider-side limits if supported and existing gateway budgets. Evaluator
   hooks require the exact specified public behavior when enabled: assess abuse
   controls without changing their contract. Owner approves whether to enable.
4. Rotate or revoke the potentially historical exposed credential if necessary.
   Review provider retention and approve any specific paid smoke test separately.

## Release sequence after approval

1. Pin and review the final source revision, container images and dependencies;
   run hosted CI, clean migrations, integration tests, privacy/authorization
   checks and a restore rehearsal. Do not infer provider verification from mocks.
2. Provision the approved VM, restricted SSH, firewall, Docker and monitoring.
   Configure TLS domains, trusted proxy and SSE without buffering. Validate
   origin handling, request limits and evaluator-hook protection. Only 80/443
   and restricted operator access should be reachable externally.
3. Create per-service restricted env files outside version control (or use a
   reviewed secrets manager). The template expects `deploy/private/` files:
   `postgres.env`, `gateway.env`, `control.env`, `refund.env`, `trace-worker.env`
   and, only for explicit evaluation, `eval-worker.env`. Populate each service
   with only the secrets it needs. Use service names `postgres`, `redis`, and
   `gateway` for private URLs. Provision and verify the pinned local embedding
   model at `deploy/models/all-MiniLM-L6-v2`, which the template mounts read
   only, and confirm scanner warmup. Do not print `docker compose config` with
   secrets.
4. Create durable volumes and encrypted off-host backups; test isolated restore
   of PostgreSQL, Redis and configuration. Run Alembic as one release step;
   seed approved catalog/config and synthetic identities with existing scripts.
   Provision the scoped refund key before starting its service. Do not run the
   evaluation worker or send provider requests automatically.
5. Start on loopback, verify health/readiness and scoped synthetic workflows,
   log/trace privacy, session cost attribution and unknown-usage handling.
   Confirm Redis persistence, trace queue recovery, alerts and rollback without
   replaying uncertain requests. Test memory and 50-stream latency on the host.
6. After privacy, hosting and public exposure approval, enable the reviewed
   HTTPS proxy and run external/incognito checks: exact evaluator contracts,
   SDK/SSE, scoped accounts, key revocation and synthetic refund flow. Run
   only specifically approved provider calls and capture costs and failures.
7. Monitor through 31 January, maintain alert ownership, and agree beforehand
   on backup retention, deletion, credential revocation and VM destruction.

Remaining blockers: no verified live topology, no proxy/TLS configuration,
no backup/restore rehearsal, no final-revision hosted CI, no approved real
refund-provider test or retention policy, and the gateway latency target is not
met or conclusively measured. The current gateway deliberately gates ordinary
real-provider dispatch; do not remove that gate without the required review.

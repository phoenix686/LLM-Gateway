# Proposed real-provider refund-agent check

**Not approved, not executed, and no test harness is claimed ready.** This is a
proposed maximum scope for a separate owner decision after the privacy and
provider-retention review. Gemini investigation remains paused; including Gemini
here does not authorize resuming it.

Use isolated synthetic customers, orders and budgets, a private loopback gateway
and no real payments. Exercise four scenarios: one ordinary tool round trip per
provider, then one request-local forced-fallback round trip in each direction.
The forced failure must occur locally before a provider send, not manipulate a
shared breaker. Each scenario permits at most two generation calls: initial
request and tool-result follow-up. Stop on any unexpected extra tool turn,
fallback, retry, missing accounting or uncertain outcome; never replay a
possibly sent call. This is a maximum of eight generation calls total, four per
provider, and at most eight separate provider token-count requests.

Before each generation, enforce an input ceiling of 1,024 tokens and output
ceiling of 128 tokens. Include system text, conversation, tool schemas and tool
results in the input estimate. Set and independently verify hard provider/account
and gateway spending caps before starting; confirm how token-count requests are
billed. Counts are estimates and provider-specific accounting can differ, so
the ceiling is not a guarantee of final charges.

For comparison only, using the historical fixture rates already recorded in this
repository (not a current price quote), four calls at each input/output ceiling
would estimate $0.0006656 for the Anthropic fixture and $0.0006144 for the
Gemini fixture, or $0.00128 combined for generation, excluding token counting,
taxes and other fees. Actual approved models, current prices, tier rules,
currency conversion, account quotas, counting charges and a contingency budget
must be verified and approved before execution.

Record call counts, model identities, tool-step success/failure, fallback
direction, reported usage and ledger states without retaining prompts, customer
details, provider outputs, tool payloads or credentials. Verify the app still
requires explicit approval and that denial creates no refund. Do not equate
model completion with a refund outcome. Any test that cannot enforce this scope
must stop before a provider request.

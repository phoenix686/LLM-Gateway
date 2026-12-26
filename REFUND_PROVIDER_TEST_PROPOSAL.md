# Proposed real-provider refund-agent check

**Not approved, not executed, and not ready for paid use.** Gemini is excluded
until the owner explicitly resumes it. The owner will rotate the Anthropic key
separately. Do not inspect credentials, call providers, change real budgets or
deploy without separate approval.

## Proposed maximum scope

Use the Anthropic API model `claude-haiku-5-5`, isolated synthetic customers
and orders, a private gateway, and no real payments. Run two scenarios: one
ordinary tool round trip with explicit approval, and one with explicit denial.
Each scenario permits at most two generation calls (initial and tool-result
follow-up): **four generation calls and four token-count requests total**.
There is no fallback, retry or automatic replay. Stop on any unexpected tool
turn, uncertain send, missing usage, rejected count, timeout, price mismatch,
unsettled attempt, or inconsistent refund result. Confirm denial produces no
refund and duplicate approval produces no second refund.

Before each generation, count the full native request, including system text,
retained conversation, tool schemas and tool results, and cap input at 1,024
estimated tokens and output at 128 tokens. Anthropic says its count endpoint
is free subject to rate limits and provides an estimate, not a billing
guarantee. Independently configure and verify a hard account/provider limit and
the gateway's existing caps. Review provider retention and the complete payload
before approving any transmission; do not retain or log payloads, outputs or
credentials. Verify account-specific access, pricing, exchange rate, quotas and
terms again before requesting approval.

On 26 December 2026, Anthropic's published standard text prices for prompts up
to 100,000 tokens were **$0.10 input / $0.50 output per million tokens** for
`claude-haiku-5-5`. At the four-call ceilings the maximum *estimated token
charge* is **$0.0006656**, excluding taxes, any other fees and any discrepancy
between token-count estimates and billed usage; it is not a spending cap or
invoice. Sources: [model and price](https://platform.claude.com/docs/en/models/haiku-5-5/overview)
and [token counting](https://platform.claude.com/docs/en/build-with-claude/token-counting).

## Mock-only readiness and blockers

`scripts/refund_mock_boundary.py` wraps the gateway's actual outbound HTTP
transport in synthetic tests. Its `MockBoundary` accepts only an in-process
`MockTransport`, the Anthropic endpoint and 128 output tokens. It performs a
mock count over the complete translated input before every send, enforces two
calls per scenario and four total, and permanently stops on uncertain outcomes.
`REFUND_GATEWAY_MAX_OUTPUT_TOKENS=128` makes the actual refund agent request that
cap instead of its default 512. The deterministic mock count is **not** a
provider tokenizer. No provider request was made by this rehearsal.

`RefundBoundary.for_approved_network()` separately constructs a direct Anthropic
transport with HTTP retries disabled; a separately supplied credential replaces
the gateway's synthetic placeholder for both counting and generation. Its count
request contains the full translated input. That factory was **not invoked**,
and there is no approved live runner. The same guard, credential forwarding
with a synthetic value, and real-model request shape were tested only with a
mock transport. Before a real test, a
separately reviewed runner must wire this guard into the gateway, verify the
account/provider hard limit and gateway caps without changing them, and verify
settlement and stop-on-uncertainty end to end. Provider token counting remains
an estimate rather than a hard billing ceiling. The normal gateway's general
real-provider gate is still closed. The owner must separately approve provider
retention and the exact paid scope.

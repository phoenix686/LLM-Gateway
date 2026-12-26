# Refund conversation context

**Status: owner-approved for local synthetic use; implemented in one process.**
Real-provider retention terms and general provider traffic remain unapproved.

## Scope and lifetime

Keep sanitized conversational text in memory, keyed by the authenticated
team, customer and refund-session identity, never by a browser-supplied identity.
The limits are the newest four complete user/assistant exchanges and 8 KiB
of UTF-8 text per session, including role framing. Evict whole oldest exchanges
when necessary; reject a single exchange that cannot fit rather than silently
truncating it. Validate the existing per-message limit separately. Expire context
after 15 minutes of inactivity, never later than session expiry, and delete it on
explicit reset, logout, revocation or expiry. Reads check expiration immediately;
a 10-second cleanup also checks revoked sessions. If that check cannot reach
the database, it clears the process-local contexts. Existing in-flight requests
may already have been sent and cannot be recalled.

The process reserves a slot for each active or retained session, capped at 256
slots. Each can retain at most 8 KiB of JSON-framed UTF-8 exchanges, so retained
content is at most 2 MiB per process, plus bounded Python object overhead. Slots
are rejected when full rather than evicting another customer's conversation.
The cap is deliberately small for a single synthetic demonstration process; it
is not an RSS limit. At most one additional waiter per session waits up to two
seconds; other concurrent requests fail safely.

A restart or process replacement loses context. Multiple processes require
session affinity or a separately reviewed shared design; this design does not
assume affinity is reliable. Persistent or shared storage requires separate
owner approval of encryption, access, retention and deletion. Reset affects
conversation context, not the refund ledger or already decided proposals.

## Privacy, policy and budgeting

Apply the current privacy and topic checks before retaining any conversational
text and again to every outgoing message, including retained context, under the
current policy. Reject safely when scanning is unavailable. Apply the gateway's
existing checks to the complete outgoing request as well; do not make a local
check a reason to bypass gateway checks. Do not retain tool payloads or tool
results as conversation text. Do not put raw history, sensitive inputs,
credentials or tool results into logs, traces, cache or evaluation records.
Provider retention and scanner false negatives remain separate owner-review
concerns.

Include retained text, framing, tools and the new message in context-window,
token and reservation estimates before dispatch. Preserve existing admission,
financial settlement, provider retry and fallback rules; uncertain attempts
must not be automatically replayed. Conversation requests remain ineligible
for caching.

## Authority and concurrency

The application, not the model or retained text, supplies the selected order,
reason, customer, team and authorization. A follow-up cannot change those
selections without an explicit user action. The existing proposal and explicit
approve/deny flow remains authoritative; model output never issues a refund.
Untrusted context must not override application instructions, authorization,
eligibility or confirmation checks.

Serialize turns per session with a bounded wait. Revalidate session ownership
and expiry before dispatch and before retaining a completed exchange. Reset or
revocation increments an in-memory generation so an older in-flight response
cannot restore deleted history. Define cancellation and provider-failure handling
without retaining half an exchange or replaying a possibly sent request. Session
revocation is authoritative for subsequent dispatch even if in-memory cleanup
fails; an already sent provider request cannot be recalled.

Gateway-call claims bind the verified team, customer and session. Read-only tool
execution revalidates the same identity while holding a session share lock.
Proposal and confirmation transactions also lock the session and verify its
team; they recheck expiry after lock waits before a refund can be written.

## Verification and outstanding review

`tests/test_refund_conversation.py` exercises bounds, expiry, reset, isolation
and bounded waiting. `tests/test_refund_playground.py` uses the real local
application and gateway with mock upstreams to exercise follow-up, cache bypass,
policy and scanner failure, cancellation, concurrent turns, in-flight
invalidation and synthetic-marker checks. Domain tests cover explicit decisions
and idempotency. These checks do not prove complete scanner recall, provider
retention, multi-process behavior, production deletion, or live-provider safety.

## Decisions requiring owner review

- Approve provider retention terms and the residual risk that local scanning
  misses sensitive text before any real-provider use.
- Approve and design any multi-process or durable/shared deployment separately.
- Verify production deletion, operational controls and reviewer access before
  deployment or general traffic. Explicit refund confirmation remains mandatory.

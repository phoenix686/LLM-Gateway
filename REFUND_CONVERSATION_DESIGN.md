# Proposed refund conversation context

**Status: proposed for owner review; not implemented or approved.** The current
playground displays a tab-only transcript but sends no prior conversation with a
new request. Its existing synthetic-only, full-refund and explicit-confirmation
boundaries remain unchanged.

## Proposed scope and lifetime

Keep sanitized conversational text in memory, keyed by the authenticated
team, customer and refund-session identity, never by a browser-supplied identity.
Proposed limits are the newest four complete user/assistant exchanges and 8 KiB
of UTF-8 text per session, including role framing. Evict whole oldest exchanges
when necessary; reject a single exchange that cannot fit rather than silently
truncating it. Validate the existing per-message limit separately. Expire context
after 15 minutes of inactivity, never later than session expiry, and delete it on
explicit reset, logout, revocation or expiry. Periodic bounded cleanup and a
global memory cap with visible, safe rejection are needed; a read must also
check expiration even if cleanup has not run.

A restart or process replacement loses context. Multiple processes require
session affinity or a separately reviewed shared design; this proposal does not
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

## Required review and tests before implementation

Owner review must approve the limits, reset behavior, memory bound and
multi-instance behavior. Tests must cover tenant/customer/session isolation;
expiry, logout, revocation and reset during an in-flight turn; scanner and policy
changes; synthetic sensitive text and injection attempts; whole-turn eviction,
byte and token limits; reservation accounting; failure and cancellation;
restart loss; and attempts to bypass selection, eligibility or explicit
confirmation. Verify provider requests, traces, cache and logs with synthetic
markers; do not infer provider retention settings from local tests.

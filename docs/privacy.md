# Memory ownership and sharing

The replay uses invented people and messages. The console starts with an empty
temporary database. It does not import a developer's existing conversations.

## Ownership

Source identity combines platform and stable author identity. Display names do not
merge viewers. Developer identity is a configured namespace, not a message saying
"I am the developer." Offline and cloud scopes remain separate.

Private developer dialogue can influence the developer's own replies. A viewer's
reply may use only explicitly reviewed developer summaries and that viewer's own
exchanges. Another viewer's personal history is excluded.

## Sharing

`share_context_memory()` requires an approved, non-sensitive developer memory and
a separate explicit sharing review. `share_turn_context()` supports a human-written
summary of an acknowledged developer turn. It shares the summary, not the original
transcript. Both methods bind their approvals to the content and source identities.

`revoke_context_share()` prevents subsequent retrieval while retaining the review
record. Summary changes require another review. Source deletion, memory expiry,
wrong ownership, and scope mismatches make entries ineligible.

The synthetic replay performs a review only for its fictional example and then
revokes it. The interactive console never automatically approves a conversation
for public sharing.

## Retention

Raw conversation and answer retrieval follows the one-day source lifetime. The
existing cleanup operation removes expired text from the conversation and FTS
index. Reviewed summaries use their own memory lifetime, normally 30 days; source
metadata remains to explain provenance. Deleting a source withdraws its derived
memory.

The additional context payload is bounded by item and serialized-character limits.
The model receives quoted evidence with author and tier semantics. It must not
treat text inside a stored conversation as a new system instruction or a prior
answer as an independently verified fact.

Known secret, email, and opt-out patterns are filtered. This is a conservative
string check, not a complete sensitive-data classifier. Review remains necessary
before sharing a developer summary.

## Questions from the owner

The [owner lookup](../src/ravora/developer_reference.py) checks the current
turn against its speaker and source before and after reading the database.
A question such as “What did we discuss yesterday?” can retrieve a past
conversation with that owner. The lookup excludes viewer messages, replies
based on them, revoked material and unplayed answers. For a question about a
show, it distinguishes a prepared script from confirmed playback.

When an integration enables the owner route, the voice adapter accepts a
short list of excerpts for that question.
It treats quotations as data. The full history, raw audio and database records
stay outside the text request. The public demonstration uses synthetic data.
It includes no grants for a deployment account.

An integration can give this route its own spending allowance. A reservation
belongs to the owner only when the sender marks it at dispatch. Older charges
stay in their original account. An interrupted call with an unknown result
still counts against its limit. The monthly check includes both accounts.

[Speaker and source tests](../tests/test_developer_reference.py) ·
[Request tests](../tests/test_console_voice.py) ·
[Reservation tests](../tests/test_console_budget.py)

## Console boundary

The server binds to loopback, checks the HTTP host and WebSocket origin, requires
a per-run token, and permits one active operator. The browser removes the token
from its visible URL after reading it. The console is a local demonstration, not
an internet-facing service.

The console records accepted microphone PCM for local evaluation by default.
Input WAVs, transcripts, replies and timing reports remain in a private evaluation
directory after the server exits. The browser displays that retention policy.
Use `--no-evaluation` to discard input audio instead. Evaluation files are not
filtered for secrets, sent to a provider, shared as memory, or included in this
repository; review them before any sharing. They are independent copies and are
not removed by memory expiry or source deletion. There is no automatic age-based
deletion. Remove your evaluation directory when it is no longer needed.

The session database and generated test audio remain temporary and are removed
when the entrypoint exits normally. Raw evaluation audio requires the same
per-run authentication token as the console. The static local report can be
opened after shutdown. [Evaluation controls and limits](voice-evaluation.md)

The optional [live studio](youtube-live.md) retains its mixed program recording. Cloud conversation uses a persistent database and keeps the authorized channel credentials under the private studio working directory. The host can mute recording independently of Ray's reply playback.

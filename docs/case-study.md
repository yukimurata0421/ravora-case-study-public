# Responsive speech with controlled memory

Ray can react to what she hears before she knows how a question ends. Speech
needs a stronger check. A speaker can correct a request or cancel it altogether.
Even a valid reply can fail during playback. Only confirmed replies should
become part of the conversation, and each viewer’s memories must stay separate.

## Responsibilities

[Follow a turn through the source](architecture/ray-next.md) to trace a paused
input, a corrected draft or a program frame. The [December 30 change record](history/2026-12-30-ray-next.md)
lists the entry points that stayed in place.

```mermaid
flowchart TD
  Input[Microphone] --> Recognition[Streaming speech recognition]
  Recognition -->|Partial| First[Provisional reaction]
  Recognition -->|Final| Last[Final reaction]
  First --> Face[Listening expression]
  Last --> Face
  Recognition -.->|Optional| Draft[Japanese reply draft]
  Draft -.-> Controller[Turn controller]
  Recognition -->|Final| Controller
  Text[Typed message] --> Controller
  Controller -->|New reply| Reply[Generate text and synthesize speech]
  Reply --> PCM[Audio playback]
  Controller -->|Approved draft audio| PCM
  Stop[Stop or disconnect] --> Fence[Invalidate turn]
  Fence --> Controller
  Fence --> PCM
  PCM -->|Matching frame count| Ack[Playback acknowledgement]
  Ack --> Store[Conversation history and memory worker]
```

The [turn controller](../src/ravora/fast_voice.py) tracks each input, orders
the work, cancels outdated replies and records playback. Adapters handle
provider protocols. The browser manages microphone access and consumes
audio frames. This separation allows text and speech providers to change
without transferring memory ownership to a provider.

The public replay substitutes synthetic adapters and a local output sink. The
console uses the same streaming session with a fake transcript and test tones.
Neither entrypoint activates the reference cloud adapters.

## Decisions

### Start synthesis while text is still arriving

A bounded queue carries text fragments into synthesis. PCM is delivered as soon
as it arrives instead of waiting for the complete reply. The original runtime
reused established RPC channels across turns. It retained a sentence-based path
for the lower-cost voice tier.

This is a latency and voice-quality tradeoff, not proof that one transport alone
caused an improvement. The [measurements](measurements.md) name the clocks,
sample sizes, startup conditions, and unverified stages.

### Save the reply and its source together

`source_events` records the input. `conversation_turns.reply` records the generated
answer. `utterances` records audio chunks and playback state. Calls and local
budget reservations have separate ledgers, including failures and unknown outcomes.

Schema version 6 adds an FTS index and a context view over the existing records.
It avoids creating a second archive of raw transcripts. The view selects completed,
acknowledged turns whose source is still available. A failed or cancelled answer
does not become reusable background.

Versions 7 and 8 add a provisional-reaction ledger and a shared per-input reaction
reservation. They do not turn interim hypotheses into conversation history or
memories. An upgrade preserves earlier attempts and unknown outcomes as consumed
reservations.

### React while listening

The [reaction worker](early-reactions.md) can change Ray’s expression while
the microphone is open. The final transcript can confirm that expression
or replace it. Schema version 10 gives new inputs one durable reservation
per stage by default. Migrated inputs retain their single shared reservation.
Cancellation, failure and an unknown outcome all consume the claimed slot.

### Check a draft before speaking

The usual path starts generating a reply from the final transcript. The
[Japanese voice controller](conversation-controls.md#optional-japanese-voice-drafts)
can start a draft while the speaker is talking. It checks the final wording,
speaker and context before releasing audio. If the speaker asks Ray to explain
something and then says “Actually, let’s stop,” the first draft’s audio is
discarded. The [focused replay](reproduce.md#focused-checks) tests that
correction. Neither path waits for the expression decision to finish.

### Control reply length at the shared instruction boundary

Both request adapters use the same character and turn-taking rules. The `brief`
policy asks for one compact spoken sentence, usually 5--12 English words, while
allowing a longer answer when the current request explicitly asks for detail.
There is no string truncation or extra summarization request. Fixed mock replies
do not evaluate the personality or enforce a word count.

### Prioritize context without confusing its author

| Tier | Evidence | Public-reply boundary |
| --- | --- | --- |
| 1 | Dialogue with the configured developer | Only an explicitly reviewed summary crosses into a viewer reply |
| 2 | Viewer comments and corresponding replies | Exchanges belong to that viewer; the developer can inspect public exchanges |
| 3 | Earlier spoken answers | Prior statements, not proof of truth; do not repeat a turn already selected above |

Current corrections and system rules take precedence over old context. A developer
preference must not be rewritten as a viewer's personal preference. Scope and stable
viewer identity are checked independently of display names.

### Make sharing a separate decision

An extracted memory can be non-sensitive and still be private. Sharing requires a
separate review. The approval binds the summary, owner, scope, and source set. A
later content change invalidates that approval; deletion and expiry also constrain
retrieval. Revocations are retained as records rather than silently deleting history.

### Treat stop as a change of generation

Every turn has a session-bound generation token. Stop, disconnect, and a new input
invalidate old callbacks. PCM packets carry the turn identity so the browser can
discard packets already queued by an earlier turn.

Only a completed stream with the expected consumed frame count can reach playback
acknowledgement and memory extraction. The replay explicitly tries to acknowledge
old audio after cancellation and expects refusal.

## What the port includes

The [public package](../publication/README.md) contains the input ledger,
turn controller, schema, browser console and standalone replays. These work
without the original host, storage mount or production observer. The
[source map](../publication/source-map.json) identifies the files in this port.

The [avatar guide](../avatar/README.md) covers the v3 room and v2 desk,
including artwork, motion code and browser bundles. The
[early recordings](recording-history.md) document a separate portrait.
Its original artwork remains outside this package.

## Live studio

The [studio](youtube-live.md) mixes a host microphone with Ray’s voice and
answers chat on YouTube and Twitch. The [dialogue router](conversation-controls.md#topic-changes-and-recall)
decides whether a turn needs earlier context. The same acknowledgement rule
applies to bilingual memory extraction. See the [studio controls](studio-operations.md#read-the-console-and-verify-delivery)
for delivery checks and the [implementation history](implementation-history.md)
for the original design decisions.

## Limits

The local checks verify state transitions, request assembly, retrieval boundaries,
and browser PCM behaviour. Mock responses do not establish live model answer
quality. Canned microphone transcription does not measure recognition accuracy.
Browser playback evidence does not establish physical listening, receiver AV,
avatar synchronization, or long-term coexistence with a production stream.

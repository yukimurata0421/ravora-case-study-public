# What’s in the public package

Use the [project README](../README.md) to try Ray offline. To inspect a
particular release, match the files in your checkout against the
[source map](source-map.json), then find its [validation record](#validation-records).
The map lists each selected file, its origin and its SHA-256 digest.

## Included

| Area | What you can run or inspect |
| --- | --- |
| Design | [Eleven decisions about voice and playback](../docs/engineering-decisions/README.md) cover drafts, interruptions, reference lookup and timing. |
| Avatar | The [v4 desk](../avatar/README.md#ray-v4-desk), [v3 room](../avatar/README.md#ray-v3-room) and [v2 desk](../avatar/README.md#ray-v2), with artwork, rig source, compiled browser code and [notices](../NOTICE.md). |
| Speech | [Listening reactions](../docs/early-reactions.md), [drafts and synthesis](../docs/conversation-controls.md#optional-japanese-voice-drafts), cancellation, playback checks and [local evaluation](../docs/voice-evaluation.md). |
| Conversation | A browser console, [bilingual interviews](../docs/character-interview.md), [host dialogue](../docs/studio-operations.md#let-ray-banter-with-the-host) and [microphone rehearsal](../docs/studio-operations.md#private-voice-rehearsal). |
| Scheduled replies | [Story selection and playback](../docs/scheduled-replies.md), spending limits and output monitoring. |
| Storage | [Rehearse a migration](../docs/storage-rehearsal.md), test the return to SQLite and measure local query times. |
| Memory | SQLite migrations, [viewer contact rules](../docs/relationships.md), source checks, [reviewed sharing and revocation](../docs/privacy.md). |
| Production tools | [Studio controls](../docs/studio-operations.md), scheduling examples, [voice workers and player observer](../docs/twitch-local-tts.md), and [broadcast reports](../docs/studio-observations.md) with synthetic data. |
| Tests | [Six offline replays](../docs/reproduce.md#checkout-only-replay), sample reports, focused tests and [measurements from past runs](../docs/measurements.md). |

### Artwork and recordings

All three studio avatars run from the files in the repository. The
[desk preview](../README.md#render-this-preview-offline) needs no separate
asset download. The [v2 tools](../avatar/README.md#render-eight-expressions)
also show how to measure layers and animate eight expressions with test tones.

The early portrait appears in the [dinner conversation](../docs/recording-history.md#november-21-conversational-smile)
and [jaw comparison](../docs/audio-timing.md#portrait-mouth-and-jaw).
These two movies and a [six-voice audition](../docs/media/voice-audition.m4a)
are the three standalone media examples in the checkout. The [recording history](../docs/recording-history.md)
links to older takes at commit `9af86c6`. You can also
[register your own portrait](../docs/reproduce.md#route-the-microphone-and-playback).

## Excluded

- Original portrait assets, unselected artwork, speech weights and private recordings.
- Microphone input, personal transcripts, existing databases, approved summaries and evaluation directories.
- Credentials, private host settings, installed production services, caches and virtual environments.

## Preparing a show

The [Japanese news guide](../docs/japanese-news-editing.md) covers article
selection, review and timing. The [English feature guide](../docs/english-trend-features.md)
describes how a trend becomes a story and when a topic counts as played.
The [participation demo](../docs/participation.md) uses fictional messages.

The [preparation script](../scripts/prepare_japanese_news.py) reads publisher
material and uses an operator-supplied budget ledger. Live preparation can
incur charges. The example leaves the series and article reading disabled.

The example scheduler’s Japanese slot at 19:00 JST requires an NVIDIA H.264
encoder and [GPU checks](../src/ravora/slot_gpu.py) for the two speech workers
and either studio avatar. The default Japanese studio profile for these
avatars uses 44.1 kHz and a pitch shift of −0.80 semitones. The
[optional Japanese worker](../docs/studio-operations.md#optional-japanese-speech-worker)
uses 48 kHz. The example calendar and previews describe local configurations.

Managed preparation uses a local image ID for each enabled language. Set
`preparation_image_ja` or `preparation_image_en` under `[twitch_live]` in your own
configuration. The [worker](../src/ravora/preparation_voice.py) requires Docker,
the corresponding speech assets under `state/tts` and the repository's
`scripts` directory. It never pulls an image.

## Earlier studio updates

<details>
<summary>Changes since the CPU speech snapshot at <code>8e39571</code></summary>

At the time of that update, 63 source files had changed. The port updated 50
corresponding public paths. The other 13 retained their previous revisions,
including a comparison movie, portable service and speech settings, renderer
files and test helpers.

| Area | Public change | Where to check |
| --- | --- | --- |
| Character and memory | First-person answers with reasons and examples, four acknowledged exchanges per viewer, and source revalidation | [Interview walkthrough](../docs/character-interview.md) |
| Intake and speech | Commit before playout, deduplicate two chat routes, reuse local clarification audio, and split an English synthesis request once on HTTP 503 | [Chat setup](../docs/twitch-live.md) and [speech behavior](../docs/twitch-local-tts.md) |
| Studio observations | Daily slot calendar, measured speech and budget counts, and a versioned public export | [Observation guide](../docs/studio-observations.md) |

</details>

## Check the payload

Run this from the repository root.

```bash
python3 scripts/validate_public.py
```

The script validates local files, hashes, private-path patterns and local
Markdown links. It does not contact the development workspace.

## Validation records

Each record describes local checks on one snapshot. For the outcome of a
specific push, match its commit to the [CI run on main](https://github.com/yukimurata0421/ravora-case-study-public/actions/workflows/ci.yml?query=branch%3Amain).

| Validated (JST) | Snapshot | Record |
| --- | --- | --- |
| 2027-01-01 | [Trace a voice interruption, a saved turn and a program frame](../docs/history/2027-01-01-ray-modules.md) | [Record](validation.json) |
| 2026-12-31 | [Record local conversation clips and distinguish a delayed acknowledgement from a lost connection](../docs/history/2026-12-31-voice-recording.md) | [Record](history/2026-12-31-voice-recording-validation.json) |
| 2026-12-30 | [Separate voice input, studio replies and program playback](../docs/history/2026-12-30-ray-next.md) | [Record](history/2026-12-30-turn-boundaries-validation.json) |
| 2026-12-26 | Count phrasing from confirmed private playback without writing to shared speech history | [Record](history/2026-12-26-playback-style-validation.json) |
| 2026-12-26 | Hide the input cache report when it cannot price the active voice session | [Record](history/2026-12-26-voice-cache-report.json) |
| 2026-12-26 | Answer owner questions from eligible sources, separate spending limits and preserve memory expiry | [Record](history/2026-12-26-owner-reference-validation.json) |
| 2026-12-26 | Store the live audience count with its broadcast ID and require evidence before switching to a new ID | [Record](history/2026-12-26-audience-binding-validation.json) |
| 2026-12-26 | Match a feature review to the correct broadcast time in PostgreSQL and reject approvals for another slot | [Record](history/2026-12-26-review-times-validation.json) |
| 2026-12-26 | Ray v4 desk, listening expressions, story references and storage rehearsal | [Record](history/2026-12-26-desk-validation.json) |
| 2026-12-23 | Japanese commentary, feature timing and pauses for viewer replies | [Record](history/2026-12-23-commentary-validation.json) |
| 2026-12-21 | Viewer reply playback, batched chat moderation and participation metrics | [Record](history/2026-12-21-reply-intake-validation.json) |
| 2026-12-20 | Ray v3 room, streaming recognition and Japanese voice playback | [Record](history/2026-12-20-ray-v3-voice-validation.json) |
| 2026-12-18 | Japanese voice drafts and listening cues | [Record](history/2026-12-18-voice-drafts-validation.json) |
| 2026-12-17 | Japanese voice cues, delivery, avatar controls and recorded rehearsal | [Record](history/2026-12-17-cohost-validation.json) |
| 2026-12-16 | Host dialogue, timing, memory separation and profile review | [Record](history/2026-12-16-cohost-validation.json) |
| 2026-12-15 | Spoken signoff and reproducible avatar tools | [Record](history/2026-12-15-signoff-avatar-validation.json) |
| 2026-12-15 | Japanese news, tier boards and viewer participation | [Record](history/2026-12-15-news-tier-validation.json) |
| 2026-12-14 | Japanese news editing and review | [Record](history/2026-12-14-japanese-news-validation.json) |
| 2026-12-12 | Japanese news desk, Ray v2, viewer handoff and offline preview | [Record](history/2026-12-12-ray-desk-validation.json) |
| 2026-12-08 | English trend stories and measured playback | [Record](history/2026-12-08-english-trend-validation.json) |
| 2026-12-07 | Interruptible article reading, parallel speech preparation and a playback-bound article card. [Studio guide](../docs/twitch-live.md#scheduled-article-readings) | [Record](history/2026-12-07-article-playout-validation.json) |
| 2026-12-02 | Studio recording takes, viewer memory and clarification, scheduled topic boards, chat review, playback recovery and optional invoice totals. | [Record](history/2026-12-02-studio-takes-validation.json) |
| 2026-11-29 | Typed host comments and per-input program speech timing in the operator console. [Usage](../docs/studio-operations.md#read-live-telemetry) | [Record](history/2026-11-29-studio-telemetry-validation.json) |
| 2026-11-29 | Playback-backed preferences and parallel preparation of the first spoken phrase. [Measurement](../docs/measurements.md#choice-and-reason-in-program-audio) | [Record](history/2026-11-29-spoken-preference-validation.json) |
| 2026-11-28 | Keep the selected reply and latest chat message visible under the scheduled topic. [Chat layout](../docs/twitch-live.md#what-viewers-see-in-chat) | [Record](history/2026-11-28-chat-layout-validation.json) |
| 2026-11-28 | Authored character interviews, playback-bound viewer recall, durable chat intake, bounded speech retries and the isolated program-audio measurements. [Interview](../docs/character-interview.md) | [Record](history/2026-11-28-character-interview-validation.json) |
| 2026-11-27 | CPU synthesis for five English and Japanese passages, with matched GPU timings. [Measurements](../docs/twitch-local-tts.md#cpu-synthesis-on-the-broadcast-host) | [Record](history/2026-11-27-cpu-speech-validation.json) |
| 2026-11-27 | Bilingual GPU voice routing, response times and a portable k3s observer. [Guide](../docs/twitch-local-tts.md) | [Record](history/2026-11-27-bilingual-gpu-validation.json) |
| 2026-11-25 | Short spontaneous turns, priority for incoming speech, independent audience sampling and broadcast reply coverage. [Broadcast observations](../docs/studio-observations.md) | [Record](history/2026-11-25-scheduled-speech-validation.json) |
| 2026-11-24 | Per-speaker admission, deadline-aware rotation and shared music questions. [Selection policy](../docs/studio-observations.md#selecting-speakers-when-chat-is-busy) | [Record](history/2026-11-24-chat-selection-validation.json) |
| 2026-11-24 | Broadcast reporting, prepared replies, scheduled shows and a validated static observation page. [Observations](../docs/studio-observations.md) | [Record](history/2026-11-24-broadcast-observations-validation.json) |
| 2026-11-24 | Progressive studio PCM, program audio and subtitle controls, transport and API graphs, conversational initiative and recall, YouTube same-event recovery and chat admission. [Studio operations](../docs/studio-operations.md) | [Record](history/2026-11-24-studio-operations-validation.json) |
| 2026-11-24 | Twitch H.264 output, bounded RTMPS reconnect, EventSub chat and bilingual program replies. [Operations record](../docs/twitch-live-operations-20261124.md) | [Record](history/2026-11-24-twitch-studio-validation.json) |
| 2026-11-23 | Media consolidation: one conversation, one same-audio comparison and the audition. No source code or new recordings. | [Record](history/2026-11-23-media-consolidation-validation.json) |
| 2026-11-23 | Japanese topic-tag retrieval, opt-out checks and three initial character interests. [Settings](../docs/conversation-controls.md#rays-interests-and-viewer-memories) | [Record](history/2026-11-23-bilingual-memory-validation.json) |
| 2026-11-22 | Portrait mesh, texture registration, jaw articulation and selectable NVIDIA or CPU HEVC encoding. [Encoder](../docs/youtube-live.md#select-the-hevc-encoder) | [Record](history/2026-11-22-avatar-hevc-validation.json) |
| 2026-11-22 | Topic saturation, per-turn retrieval control and source-linked topic suggestions. [Routing](../docs/conversation-controls.md#topic-changes-and-recall) | [Record](history/2026-11-22-dialogue-routing-validation.json) |
| 2026-11-22 | Live studio, channel authorization, chat streaming, microphone mixing, local STT with a model digest manifest. [Studio guide](../docs/youtube-live.md) | [Record](history/2026-11-22-live-studio-validation.json) |
| 2026-11-21 | Listener-centered questions, persona cues at playback onset and independent microphone mute. [Controls](../docs/conversation-controls.md#listening-speaking-and-muting) | [Record](history/2026-11-21-listener-and-mute-validation.json) |
| 2026-11-21 | Evaluation recorder, authenticated browser review and installed command. [Voice evaluation](../docs/voice-evaluation.md) | [Record](history/2026-11-21-voice-evaluation-validation.json) |
| 2026-11-21 | Registered upper-lip renderer, manifest validation and the dinner recording with its frame-spacing result. [Conversational smile](../docs/audio-timing.md#conversational-smile) | [Record](history/2026-11-21-upper-lip-validation.json) |
| 2026-11-20 | Speaker audition, hands-free input, caller-supplied avatar binding, source-backed episodes, developer ownership and transactional reply reservations. | [Record](history/2026-11-20-conversation-and-voice-validation.json) |
| 2026-11-20 | Prepared-audio adapter and the live renderer's default articulation. [Measurements](../docs/recording-history.md#concept-02-default-motion) | [Record](history/2026-11-20-default-motion-validation.json) |
| 2026-11-19 | The earlier dinner recording and its mouth motion. | [Record](history/2026-11-19-thinking-conversation-validation.json) |
| 2026-11-18 | Speaker-grounded expression classification and the rule for keeping a provisional expression. [Expression selection](../docs/early-reactions.md#expression-selection) | [Record](history/2026-11-18-expression-policy-validation.json) |
| 2026-11-18 | Two-stage reactions and media timing; the initial public snapshot. | [Record](history/2026-11-18-reaction-and-media-timing-validation.json) |
| 2026-11-17 | Viewer relationship port. | [Record](history/2026-11-17-relationship-port-validation.json) |
| 2026-11-17 | Provisional reaction port. | [Record](history/2026-11-17-early-reaction-validation.json) |
| 2026-11-16 | Original archive stage. | [Record](history/2026-11-16-validation.json) |

The recorded measurements describe finite development runs. The package provides
the replays and reference modules for separate reproduction.

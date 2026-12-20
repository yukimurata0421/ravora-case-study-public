# Public case-study boundary

This directory records an allowlisted source port, not a wholesale copy of the
development workspace. [source-map.json](source-map.json) lists exact, adapted, and
extracted source files with hashes. Generated case-study files are also listed.

## Included

- source-backed SQLite memory, session usage and chat admission across forty schema migrations;
- three-tier retrieval, explicit summary sharing, and revocation;
- [Microphone rehearsal](../docs/studio-operations.md#private-voice-rehearsal), Japanese speech boundaries, optional voice cues and independent performance controls. The scripts use operator-supplied material. No recordings or speech model weights are included.
- [opt-in host dialogue](../docs/studio-operations.md#let-ray-banter-with-the-host), playback timing and fictional profile review;
- deterministic viewer contact state, daily caps, and qualitative request background;
- streaming orchestration, input ledgers, and session-bound playback fences;
- provisional and final transcript reactions with a durable reservation for each stage;
- phone timing, mouth geometry and PCM-based video timestamps;
- [Ray v3](../avatar/README.md#ray-v3-room), room artwork, high-resolution mouth and body layers, camera, subtitles and a staged preview.
- [Japanese streaming speech](../docs/conversation-controls.md#optional-japanese-voice-drafts), final transcript checks, speech synthesis routes and browser playback.
- [Ray v2](../avatar/README.md), its 27 PNG layers, rig, compiled renderer and attribution files;
- Japanese article preparation, screened desk notes, chat handoff and playback resumption;
- a registered WebGL face renderer and a masked gaze-frame builder for user-supplied artwork;
- authored bilingual character interviews, topic selection and viewer-scoped recall of acknowledged replies;
- reference provider interfaces, offline replays and an optional live studio;
- a packaged browser console, synthetic fixtures, and focused tests;
- automatic local evaluation capture, condition-specific latency percentiles,
  human review labels, transcription edit counts, and an installed review command;
- aggregate historical observations with explicit measurement limits;
- sanitized operations records for the YouTube and Twitch studio runs;
- a count-only public observation schema, static page and fictional broadcast fixture;
- bilingual GPU speech workers, language routing, program-onset measurements and a k3s public-player observer;
- portable, opt-in per-slot, market and publication timers, user-service and launcher examples.

The working tree keeps three audio and video recordings: the
[README conversation](../README.md#see-it-in-30-seconds), a same-audio
[jaw comparison](../docs/audio-timing.md#current-mouth-and-jaw), and the six-voice
[audition](../docs/media/voice-audition.m4a), which is the only audio-only file.
Earlier recordings are linked from the [recording history](../docs/recording-history.md)
at commit `9af86c6` instead of being kept in the clone.

## Excluded

- dotenv secrets, existing databases, raw evidence, caches, and virtual environments;
- other avatar projects, model weights, raw capture files and private recordings;
- microphone recordings, personal transcripts, profile databases, approved summaries and local evaluation directories;
- host storage identifiers, private project defaults, installed production
  units, operator credentials, and production-only controls.

## Ray v2 tools

The [avatar walkthrough](../avatar/README.md) builds a timeline from synthetic
scores and tones. It covers part measurement, expression mapping, vowel
alignment and local video encoding. The scripts reuse the published PNGs.
The reference portrait, original session, viewer messages and voice model
are excluded. The optional voice path takes an explicit local socket.

## Japanese news desk

The [editorial walkthrough](../docs/japanese-news-editing.md) covers source
selection, rejected paragraphs, a second review and speech duration checks.
It includes aggregate replay results and offline tests with fictional stories.

The [offline preview](../README.md#render-this-preview-offline) uses a fictional story.
The optional [preparation script](../scripts/prepare_japanese_news.py) reads publisher
materials and uses an operator-supplied budget ledger. Live preparation can incur
model charges. The example leaves both the series and article reading disabled.
The scheduled Japanese 19:00 Ray v2 path checks the avatar renderer and voice
workers for GPU support and requires the NVIDIA H.264 encoder. The voice setting
uses 44.1 kHz and a pitch shift of -0.8 semitones. No voice archive is bundled.
Managed preparation uses a local image ID for each enabled language. Set
`preparation_image_ja` or `preparation_image_en` under `[twitch_live]` in your own
configuration. The [worker](../src/ravora/preparation_voice.py) requires Docker,
the corresponding speech assets under `state/tts` and the repository's
`scripts` directory. It never pulls an image.

The portable scheduler keeps its own example calendar. Neither the example nor
the screenshot describes the current state of a channel. For the transition
rules, see the [playback tests](../tests/test_desk_turns.py).

## English feature preparation

The [English trend feature record](../docs/english-trend-features.md) covers publisher matching, the share of Ray's personal reactions in the final script, measured local audio and the slot completion count.

## Changes since the CPU speech snapshot

At `8e39571`, 63 public paths referred to source files whose current development
hash had changed. This port updates 50 of those public paths and adds the modules,
migrations, tests and examples needed to run them. The other 13 keep their
previous public versions. They cover the approved comparison movie, the portable
slot service and speech policy, the extracted output validator, public renderer
modules and styles, and public test helpers and suites. Their source hashes
continue to identify the revisions actually used in the public tree.

| Area | Public change | Where to check |
| --- | --- | --- |
| Character and memory | First-person answers with reasons and examples, four acknowledged exchanges per viewer, and source revalidation | [Interview walkthrough](../docs/character-interview.md) |
| Intake and speech | Commit before playout, deduplicate two chat routes, reuse local clarification audio, and split an English synthesis request once on HTTP 503 | [Chat setup](../docs/twitch-live.md) and [speech behavior](../docs/twitch-local-tts.md) |
| Studio observations | Daily slot calendar, measured speech and budget counts, and a versioned public export | [Observation guide](../docs/studio-observations.md) |

## Check the payload

```bash
python3 scripts/validate_public.py
```

The script validates local files, hashes, private-path patterns and local
Markdown links. It does not contact the development workspace.

## Validation records

Each record describes the local checks made before that snapshot was delivered.
It does not assert the outcome of a later push or remote workflow; the
repository's Actions tab shows those. Historical runtime test counts and API
measurements are kept separate from portable-package validation. Older records
are retained unchanged.

| Validated (JST) | Snapshot | Record |
| --- | --- | --- |
| 2026-12-20 | Ray v3 room, streaming recognition and Japanese voice playback | [Record](validation.json) |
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

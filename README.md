# RAVORA

Ray is a virtual host who presents the news in Japanese and English. Between
stories she takes questions from chat and invites viewers to challenge her
rankings. RAVORA brings her voice, expressions, subtitles and chat together
in a live video stream.

[Render this desk](#render-this-preview-offline) · [Try a conversation](#offline-console) · [Explore the code](#how-it-works) · [Set up the studio](#live-studio)

![Ray behind a desk with a question about a weekend night train and a subtitle for her reply.](docs/media/ray-v4-desk.png)

*Ray’s desk, v4. In this fictional segment, a viewer asks how far Ray would
travel on a weekend night train. Ray would go for breakfast at the harbor
market.* [See the v3 room with the same question](avatar/README.md#ray-v3-room).

## How it works

> “Could you explain that again from the beginning? … Actually, let’s stop.”

Ray can look interested as soon as she hears the question. If she starts
explaining too early, she talks over the correction. The Japanese voice tests
use this [change of mind](docs/reproduce.md#focused-checks) to check when
it’s safe to speak.

1. **When to react.** Streaming speech recognition (STT) sends partial
   transcripts. [Listening reactions](docs/early-reactions.md) can change
   Ray’s expression while the microphone is still open.
2. **When to speak.** With [Japanese drafts](docs/conversation-controls.md#optional-japanese-voice-drafts)
   enabled, Ray can prepare a reply before you finish. Optional local
   speech synthesis (TTS) can even prepare the audio.
   The [turn controller](src/ravora/fast_voice.py) checks the final words and
   context before playback. Here it discards the explanation and answers
   “Okay, I’ll stop here.”
3. **What to remember.** The player confirms how many audio frames it consumed.
   Only a reply with a matching playback acknowledgement can enter
   conversation history. [Memory rules](docs/privacy.md)
   keep private conversations out of public replies unless a summary
   has been approved for sharing.

On screen, the [v4 rig](avatar/README.md#ray-v4-desk) follows the sound of
Ray’s voice. The [desk overlay](src/ravora/desk_v4.py) keeps the topic
in view and the spoken line below. When Ray pauses to think, the
previous subtitle clears. Her gaze and expression carry the pause.

## Try it offline

Run these examples from the repository root. Each works without service
credentials, voice models or a streaming account.

### Run the offline checks

The replay needs Python 3.11+ and SQLite with FTS5 and JSON support.

```bash
python3 scripts/demo.py replay
```

Look for `PASS_CASE_STUDY_REPLAY` and `"stale_audio_fenced_after_cancel": true`
in the JSON report. The replay simulates playback. You can also
[replay a character interview](docs/character-interview.md) or
[run all five examples](docs/reproduce.md#checkout-only-replay).

### Render this preview offline

To recreate the still above, use Linux, Python 3.12+, Chromium with WebGL
and Noto CJK fonts. Choose a new output filename.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install '.[youtube-live]'
.venv/bin/ravora-ray-preview --desk "$HOME/ray-desk.png"
```

The command starts a temporary local server, draws one 1920 × 1080 frame
and exits. Use `--desk` for v4, `--room` for v3 or omit both flags for v2.
The [avatar guide](avatar/README.md) covers switching renderers and rebuilding the browser code.

### Offline console

Use the same virtual environment or create one with `python3 -m venv .venv`.

```bash
.venv/bin/python -m pip install '.[console]'
.venv/bin/ravora-case-study serve --seconds 120 --no-evaluation
```

Open the printed URL. Type a message or hold Space to speak. The console
uses a simple face, a simulated transcript, scripted replies and a test tone.
Try stopping a reply while the tone is playing.

`--no-evaluation` disables recording for review. Without it, the console
retains evaluation data, including microphone input and transcripts, under
`.runtime/` by default. With a configured host microphone you can
[record an MP4](docs/voice-evaluation.md#record-a-conversation-clip) of the timing
chart, your voice and the reply. Video starts only when you select **Start recording**.

Run `python3 -B scripts/demo.py voice-guard` to see how a conversation
[handles a delayed acknowledgement](docs/history/2026-12-31-voice-recording.md#when-to-stop).
The example uses synthetic transport observations and needs no GPU.

## Live studio

The studio mixes Ray’s voice and a host microphone into a 1080p30 program.
Start with a [local recording](docs/youtube-live.md#start-a-local-recording).
To use the desk shown above, copy the [v4 configuration](examples/ray-v4.toml)
into your studio settings as described in the [avatar guide](avatar/README.md#ray-v4-desk).
Publishing and real speech services require separate setup and can incur charges.

You can also [rehearse a storage migration](docs/storage-rehearsal.md) and
[trace one scheduled reply](docs/scheduled-replies.md) without a stream key.

| I want to… | Start here |
| --- | --- |
| Run a show | [Twitch](docs/twitch-live.md) · [YouTube](docs/youtube-live.md) · [Host controls](docs/studio-operations.md) |
| Choose a voice | [Console voices](docs/conversation-controls.md#japanese-voice-output) · [Broadcast voices](docs/twitch-local-tts.md) |
| Plan a segment | [Japanese news](docs/japanese-news-editing.md) · [English features](docs/english-trend-features.md) · [Rankings and appeals](docs/participation.md) |
| Talk with Ray on air | [Co-host dialogue](docs/studio-operations.md#let-ray-banter-with-the-host) · [Returning viewers](docs/relationships.md) |
| Check a broadcast | [Program audio and delivery](docs/studio-observations.md) · [Timing measurements](docs/measurements.md) |

## Code and evidence

- [Follow a turn through Ray](docs/architecture/ray-next.md) maps speech, drafting, playback and history to their Python modules. See the [first split](docs/history/2026-12-30-ray-next.md) and the [follow-up on interrupted speech, storage and provider adapters](docs/history/2027-01-01-ray-modules.md).
- [Architecture](docs/case-study.md) explains how recognition, speech, cancellation and memory interact.
- [Voice and playback decisions](docs/engineering-decisions/README.md) explain how Ray handles corrections, interrupted replies and source checks.
- [Reproduction guide](docs/reproduce.md) lists focused tests, sample reports and the limits of simulated playback. [CI runs on main](https://github.com/yukimurata0421/ravora-case-study-public/actions/workflows/ci.yml?query=branch%3Amain) show the results for each push.
- [Avatar versions](avatar/README.md#avatar-versions) shows how to render all three studio layouts. The [recording archive](docs/recording-history.md) preserves the original portrait demos.

The [public package](publication/README.md) includes the artwork and renderer
source for all three studio versions. Voice weights, private recordings, conversation
databases and credentials stay outside the repository. See [NOTICE](NOTICE.md)
before reusing the code or artwork. The project has no general redistribution license.

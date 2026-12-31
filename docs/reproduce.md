# Reproduce Ray’s offline examples

[Run six examples](#checkout-only-replay) · [Test a correction](#focused-checks) · [Try the console](#optional-browser-console) · [Draw the v4 desk](../README.md#render-this-preview-offline)

## Checkout-only replay

For a smaller download that includes the current demos, use
`git clone --depth 1 https://github.com/yukimurata0421/ravora-case-study-public.git`.
Run the commands below from the repository root.

```bash
python3 -B scripts/demo.py replay
python3 -B scripts/demo.py early-reaction
python3 -B scripts/demo.py relationships
python3 -B scripts/demo.py character-interview
python3 -B scripts/demo.py media-timing
python3 -B scripts/demo.py voice-guard
python3 -B scripts/validate_public.py
```

No account, API key, model weights, audio tool, GPU, or host service is required.
Use Python 3.11 or later with SQLite support for FTS5 and JSON functions.
The replay checks for both when it initializes the schema.

The replay creates its own private temporary directory. Its database and waveform
fixtures are removed when it exits. `--report <new-file.json>` writes only the
sanitized synthetic result and refuses to overwrite an existing file.

| Example report | What to check |
| --- | --- |
| [Replay](../examples/replay-report.json) | A cancelled reply cannot play late audio. A revoked summary leaves the public context. |
| [Early reaction](../examples/early-reaction-report.json) | A provisional expression can arrive while the speaker is talking. The final transcript determines the reply in this replay. |
| [Relationships](../examples/relationship-report.json) | Daily contact limits and viewer identity stay separate across conversations. |
| [Character interview](../examples/character-interview.json) | Ask why Ray streams, then ask for an example. Follow the same idea through several turns. |
| [Conversation guard](history/2026-12-31-voice-recording.md#when-to-stop) | The next sample confirms progress on the same connection. Changing connections then stops the replay. |
| [Media timing](../examples/media-timing-report.json) | Mouth shapes and video timestamps follow the audio sample clock. |

The examples use synthetic inputs. Their clocks exercise the order of events.
For response times measured during a show, see [the timing studies](measurements.md).

## Installed package

```bash
python3 -m venv .venv
.venv/bin/python -m pip install '.[console,observations]'
.venv/bin/ravora-case-study replay
.venv/bin/ravora-case-study early-reaction
.venv/bin/ravora-case-study relationships
.venv/bin/ravora-case-study character-interview
.venv/bin/ravora-case-study media-timing
.venv/bin/ravora-case-study voice-guard
.venv/bin/python -m unittest discover -s tests -v
```

Schema files are packaged with the module, so replay does not depend on a source
checkout. The validation record also covers running the installed wheel from an
unrelated working directory.

Run `node --test tests/check_media.mjs` to check the browser modules with synthetic
phonemes, an interleaved mesh, and a stub encoder. The optional native Python
alignment test uses a locally synthesized utterance and requires the
`phone-alignment` extra, FFmpeg, and the local speech library.

## Focused checks

After installation, try the [change of mind](../README.md#how-it-works) from
the project README. The test prepares a reply to a question and then changes
the ending of the transcript. Only the answer to the correction may play.

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_host_pipeline.py' -k changed_negative_tail -v
```

For another check, change the filename after `-p` and omit `-k changed_negative_tail`.
Some studio tests require the `youtube-live` extra.

| Question | Test or walkthrough |
| --- | --- |
| How does the browser play a reply at the selected sample rate? | [Voice playback](../tests/test_voice_playback.py) |
| Can a host stop a running joke or start a fresh take? | [Co-host dialogue](../tests/test_cohost.py) · [Recording takes](../tests/test_studio_takes.py) |
| How can Ray show interest while speaking dryly? | [Voice and acting](studio-operations.md#voice-and-acting) · [Rehearsal script](../examples/cohost-recording.txt) |
| Whose preference does Ray remember? | [Ambiguous references](../tests/test_viewer_subject.py) · [Bilingual answers](../tests/test_spoken_taste.py) |
| What happens to an unplayed or deleted reply? | [Conversation history](../tests/test_conversation_context.py) |
| Can a viewer interrupt an unscripted turn? | [Scheduled playback](../tests/test_twitch_audience_idle.py) · [Broadcast report replay](studio-observations.md#try-the-pipeline-offline) |

## Test results

The [validation index](../publication/README.md#validation-records) lists local
checks by date. For the result of a push, match its commit to a
[CI run on main](https://github.com/yukimurata0421/ravora-case-study-public/actions/workflows/ci.yml?query=branch%3Amain).
The workflow runs offline. It cannot verify microphone recognition quality,
a live channel or what a viewer heard.

<details>
<summary>Archived results for the November 23, 2026 media snapshot</summary>

The November 23 media snapshot (`b1ea343`) has the following recorded results.
The Python total includes skips. Each listed run finished with zero failures and
zero errors.

| Environment | Python tests | Skipped | Node.js browser module tests |
| --- | ---: | ---: | --- |
| Local Python 3.14.4, checkout and installed package | 348 each | 1 each | Not run (Node.js unavailable) |
| CI, Python 3.11 | 345 | 31 | 14 passed |
| CI, Python 3.13 with live studio dependencies | 348 | 1 | 14 passed |

The local skip was the optional phone-alignment test. The CI job logs list the
individual skips for each environment. [Local record for `b1ea343`](https://github.com/yukimurata0421/ravora-case-study-public/blob/b1ea343c74e820fa4a134fbc1ab159e2f995a22b/publication/validation.json) ·
[CI run for `b1ea343`](https://github.com/yukimurata0421/ravora-case-study-public/actions/runs/45100444264)

</details>

## Optional browser console

The console uses a simple face and scripted replies. To see the studio artwork,
[render the v4 desk](../README.md#render-this-preview-offline) separately.

```bash
.venv/bin/python -m pip install '.[console]'
.venv/bin/ravora-case-study serve --seconds 120 --no-evaluation
```

Open the printed URL in a local browser. The server uses the requested HTTP
port and the adjacent port for its authenticated WebSocket. Type without
microphone permission, or hold the microphone button for a canned transcript
and a test tone. The console ignores inherited provider keys.

<details>
<summary>View the conversation controls</summary>

![Example of the conversation console](images/console.png)

</details>

Stopping playback or disconnecting cancels the turn. The server exits after
120 seconds or on Ctrl-C. Normal shutdown removes the temporary database and
reply WAVs. A crash can leave temporary files.

The command above disables [evaluation recording](voice-evaluation.md).
Omit `--no-evaluation` to keep microphone audio, transcripts, reviews and
timings. The server prints the report directory. Use `--evaluation-dir PATH`
to choose a new destination.

## Route the microphone and playback

The mock console defaults to browser input and playback. Hold Space or the talk
button for manual turns. Automatic mode sends a turn after a pause. Hands-free
mode also waits for speech before starting a turn and listens again after playback
or an empty transcript. Stop or hide the tab to leave hands-free mode. The mock
recognizer still returns a fixture. Its turn-taking controls work with real PCM.

For a Linux capture host and a separate playback browser, give the console a
TOML file using `ravora-case-study serve --config voice.toml --no-evaluation`. One configuration is shown below.

```toml
[developer_voice]
input_source = "dell"    # host ALSA capture; "windows" selects the browser
dell_device = "USB,0"    # replace with the card ID and PCM number from arecord -l
end_mode = "handsfree"   # manual, auto, or handsfree
end_silence_ms = 800
session_seconds = 7200
port = 8767
```

From the playback machine, forward both loopback ports over SSH and run the
console on the capture host. Replace the SSH alias and config path with your own.

```powershell
ssh -t -o ExitOnForwardFailure=yes -L 127.0.0.1:8767:127.0.0.1:8767 -L 127.0.0.1:8768:127.0.0.1:8768 voice-host "ravora-case-study serve --config voice.toml --no-evaluation"
```

Open the printed launch URL in the playback browser. A reload reuses the tab's
session token. A second connected tab receives a conflict. The two-hour limit
is measured from launch. Browser-only use needs no ALSA device or SSH.

The fullscreen stage has a 1920 × 1080 drawing surface and a synthetic face.
To use registered artwork, install the `avatar` extra and add a `[pngtuber]`
section to the same TOML. Set `manifest` to a path under `assets/pngtuber/`
relative to the TOML directory. One configuration is shown below.

```toml
[pngtuber]
manifest = "assets/pngtuber/manifest.json"
open_threshold_db = -32
close_threshold_db = -42
hold_ms = 80
blink_interval_ms = 3800
blink_duration_ms = 150
```

The minimal manifest has an `images` object with `idle` and `talking` entries.
Each entry supplies a relative PNG `path` and its hex `sha256`. Optional blink
poses, a registered rig and expression-vowel patches use the same binding.
The console validates the asset root, file hashes, dimensions and geometry
before serving these files. [Avatar binding](../src/ravora/pngtuber.py)

With registered expression-vowel artwork, a manifest can also supply
`upper_lip_layers.happy`. List the layers in increasing `opening` order from
0 to 1. For each layer provide its RGBA PNG path and SHA-256, its pixel
`offset` on the idle portrait, and the `outer` and `inner` lip edges as 31
pairs of crop-local pixel coordinates each. Hardware WebGL2 blends these
layers during a spoken smile. The 2D fallback uses the talking and blinking
sprites and overlays any registered facial expressions. The built-in synthetic
face still works without artwork. [Conversational smile](audio-timing.md#conversational-smile)

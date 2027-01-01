# Recording a conversation and handling delayed acknowledgements

December 31, 2026 · [Console guide](../voice-evaluation.md#record-a-conversation-clip) · [Source map](../../publication/source-map.json) · [Local checks](../../publication/history/2026-12-31-voice-recording-validation.json)

## When to stop

One observation of an established TCP connection can arrive before its next
acknowledgement. Ending the conversation on that observation can interrupt
startup even if the next sample shows progress. Run the example with
`python3 -B scripts/demo.py voice-guard`.

| Observation in the replay | Decision |
| --- | --- |
| The connection has acknowledged 1,000 bytes. | Establish the baseline. |
| The queue overflow counter increases by one. The byte count stays at 1,000 and the socket remains established. | Wait for the next distinct sample within 1.6 seconds of the observation. Duplicate reads cannot extend this window. |
| The same connection reaches 2,000 acknowledged bytes. The encoder and speech processor have distinct device identifiers. | Warn once and continue. |
| The connection generation changes. | Stop even though the byte count increased. |

The [guard](../../src/ravora/voice_stream_guard.py) also stops on a confirmed
stall, recovery activity, missing or stale data, counter regression or a
change of encoder or runtime identity. A second sample without progress ends
the wait. The strict mode used by automated checks stops immediately.

The public replay supplies fictional observations and device identifiers.
It never reads a live socket, changes a broadcast or starts a recovery action.
A TCP acknowledgement alone cannot show what a viewer heard.

## Why the recording control disappeared

The development launcher disabled evaluation on every start. The recording
control requires an active evaluation session, so the browser correctly hid it.
The public [console](../../src/ravora/case_study.py) now reports whether
recording is available for the host microphone. The server checks the same
session when a clip starts and before returning the encoded movie.

The portable console keeps the controls in the conversation tab. The
[recorder](../../src/ravora/web/developer/voice-movie.js) taps the playback
worklet, so a reply discarded before playback contributes no sound. The
[host](../../src/ravora/voice_movie.py) accepts input only for the current
clip and [renders the chart](../../src/ravora/voice_movie_render.py) from
numeric events. A missing timing observation leaves a metric blank.

## Reproduce the browser check

With the console and image dependencies installed, make Playwright available
to Node and install its Chromium browser. Set `CHROMIUM_PATH` if using an
existing Chromium executable. Run from the repository root on Linux.

```bash
python3 -B tests/voice_movie_browser.py
```

The [test](../../tests/voice_movie_browser.py) substitutes a 440 Hz signal for
the microphone. The browser uses the console's authenticated WebSocket,
acknowledges playback and saves a temporary clip. The test decodes the MP4
and checks that the input precedes the 220 Hz reply. It also checks format,
duration agreement and rejection of clips under three seconds. The test
uses no physical microphone, provider credentials or broadcast destination.

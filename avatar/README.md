# Ray avatars

[Render the v4 desk](../README.md#render-this-preview-offline) to see Ray in
the studio. The package includes the artwork, fonts and compiled browser code.
You only need the JavaScript build tools when changing the renderer.

## Avatar versions

| Version | What you see | How to explore it |
| --- | --- | --- |
| [Ray v4](#ray-v4-desk) | A fixed front view, layered character and desk, with the question and caption beside Ray | `ravora-ray-preview --desk desk.png` |
| [Ray v3](#ray-v3-room) | A room at night with a moving camera, viewer letters and two discussion boards | `ravora-ray-preview --room room.png` |
| [Ray v2](#ray-v2) | A news desk with a separate observation, caption and chat | `ravora-ray-preview desk.png` |
| [Early portrait](#early-portrait) | A close-up face alongside a panel of conversation events | [Watch the recorded exchange](../docs/recording-history.md#november-21-conversational-smile) |

The [offline console](../README.md#offline-console) is a separate tool for
checking turn-taking. Its default face makes microphone and playback states
visible even when no portrait is configured.

## Ray v4 desk

![Ray at the desk with a question and a Japanese caption](../docs/media/ray-v4-desk.png)

To use this view, replace the whole `[program_avatar]` table in a copy of
[the example studio configuration](../examples/studio-nvenc.toml) with [the v4 table](../examples/ray-v4.toml).
Keep a copy of the previous table to switch back. A restart of your local preview
loads the new selection. The command `ravora-ray-preview --desk desk.png` selects
the same built-in renderer directly.

The [browser entry point](v4/src/program.ts) draws the [rig](v4/src/rig.ts)
between the background and the foreground. The camera stays in front of the
desk. The scene preserves the character’s original color and outline.
The [overlay](../src/ravora/desk_v4.py) positions the onscreen text.
The [manifest](../src/ravora/web/live/ray-v4/manifest.json) binds 61 PNG files,
three data files, four fonts and the compiled renderer. The editable drawing
project and the studio editor are outside this package.

From the repository root, use the Node.js version described under
[Rebuild the room](#rebuild-the-room).

```bash
npm --prefix avatar ci --ignore-scripts
npm --prefix avatar run test:v4
npm --prefix avatar run build:v4
cmp avatar/v4/dist/ray-v4.js src/ravora/web/live/ray-v4/ray-v4.js
```

The build writes to `avatar/v4/dist/`. It leaves the packaged renderer and
its digest intact. The comparison should be silent on the pinned toolchain.

## Ray v3 room

![Ray in the v3 room with a night train question on the wall and her reply below](../docs/media/ray-v3-room.png)

The [program](v3/src/program.ts) controls the camera, the two boards and the
[rig](v3/src/rig.ts). The rig uses the audio envelope and vowel shape to deform
a single visible mouth. The [room overlay](../src/ravora/room_overlay.py)
places the headline, viewer message and caption using the camera position for
the same frame. The [packaged files](../src/ravora/web/live/ray-v3/manifest.json)
include the room, 27 base layers, high-resolution replacements, motion profile
and four fonts. The preview reads them locally.

### Select the studio renderer

To use v3 in the studio, replace the entire `[program_avatar]` section of a
copy of [the example](../examples/studio-nvenc.toml) with
[the v3 section](../examples/ray-v3.toml). Keep the original section to switch
back to v2. The scheduled Japanese GPU checks still apply. The optional
`[twitch_live]` setting `ja_gpu_compositor = true` needs NVIDIA OpenCL and
hardware video decoding in that slot.

### Rebuild the room

Use Node.js 22 and npm 10. Run these commands from the repository root.

```bash
npm --prefix avatar ci
npm --prefix avatar run build:v3
cmp avatar/v3/dist/ray-v3.js src/ravora/web/live/ray-v3/ray-v3.js
```

When changing an asset, update its SHA-256 in the manifest, then pin the digest
of the manifest in both the v3 example and [the preview](../src/ravora/ray_preview.py).
After reinstalling the package, run the browser tests from the repository root.

```bash
RAY_TEST_BROWSER=1 .venv/bin/python -m unittest discover -s tests -p 'test_room_overlay.py'
```

The browser tests use software WebGL. They cover zoom, board transitions and
discarding stale video on encoder failure when the browser supports H.264.

## Ray v2

![Ray at the v2 desk with a story, an observation and two viewer messages](../docs/media/ray-desk-v2.png)

The v2 desk gives the headline, Ray’s observation and chat their own space.
The writer can propose a brief observation alongside the script. The desk
hides it if the note is missing or repeats the headline.
When a viewer gets the floor, Ray looks toward chat and holds the next news
chunk. The [playback tests](../tests/test_desk_turns.py) cover the handoff.

<details>
<summary>View the v2 design gallery</summary>

These 1280 × 720 references use staged chat and sample stories.

| Reading a story | Replying with a memory |
| --- | --- |
| ![Article and reaction](../docs/media/ray-desk-v2/ray_desk_v2_news.png) | ![A recalled detail and reply target](../docs/media/ray-desk-v2/ray_desk_v2_memory.png) |
| Thinking during a host turn | Welcoming a newcomer |
| ![Host conversation](../docs/media/ray-desk-v2/ray_desk_v2_creator.png) | ![Introduction with Ray’s interests](../docs/media/ray-desk-v2/ray_desk_v2_intro.png) |

[Observer Glass](../docs/media/ray-desk-v2/ray_desk_v2_tech.png) is a separate
technical design study. The [participation demo](../docs/participation.md)
shows the ranking board and verdict cards used in the v2 layout.

</details>

The [program entry point](src/program.ts) drives the [rig](src/rig.ts) and
[physics](src/physics.ts). The [layer metadata](../src/ravora/web/live/ray-v2/assets/parts_meta.json)
describes the [27 PNG layers](../src/ravora/web/live/ray-v2/assets/parts).
The loopback server verifies the manifest digest and each asset before serving
the model. A changed layer or script fails the check until its hash and the
manifest digest are updated together.

### Render eight expressions

From the repository root, use a fresh Python environment, Chromium with WebGL
and FFmpeg with the H.264 and AAC encoders. Choose new output paths.

```bash
python3 -m pip install '.[youtube-live]'
python3 avatar/scripts/validate_parts.py
python3 avatar/scripts/jev_lipsync_bridge.py
python3 avatar/scripts/build_demo_audio.py /tmp/ray-phrases
python3 avatar/scripts/render_demo_video.py /tmp/ray-phrases /tmp/ray.mp4 --software
```

The demo plays five short tones per pose. It takes 168 video frames at 30 fps
to cover all eight poses. The WAV and MP4 each last 5.6 seconds. The software
renderer can take longer than that to produce the movie. Omit `--software`
to let the browser use hardware acceleration when available.

#### From a score to a frame

1. [The bridge](scripts/jev_lipsync_bridge.py) accepts a JEV reaction with
   joy, surprise and concern in the range 0 to 1. It picks a pose, intensity,
   head angles and gaze direction. The example supplies eight synthetic inputs.
   Pass your own scores to `map_jev_to_avatar` to try a different reaction.
2. [The audio builder](scripts/build_demo_audio.py) writes `demo_audio.wav`
   and `timeline.json`. It uses vowel durations when present. When
   `vowel_length` is zero, it estimates boundaries from the voiced interval,
   the ordered moras and pause weights. Energy controls jaw opening. Each of
   the five Japanese vowels changes the shape or rounding of the mouth.
3. [The renderer](scripts/render_demo_video.py) checks that the sample and
   frame counts agree. It drives headless Chromium through the local program
   WebSocket and sends one JPEG per frame to FFmpeg. The server exposes only
   the pinned model and its background. The audio stays local.

To use a separately installed AivisSpeech engine with the Kanon style, set
`AIVIS_SOCKET` to its Unix socket and choose your own lines. Each `--text`
adds one phrase. Set `--style` if the installation uses another style ID.

```bash
python3 avatar/scripts/build_demo_audio.py /tmp/ray-voice --socket "$AIVIS_SOCKET" --text "Aiueo"
python3 avatar/scripts/render_demo_video.py /tmp/ray-voice /tmp/ray-voice.mp4 --software
```

The builder requests mono 16-bit PCM at 44.1 kHz, adjusts the requested
speech speed and uses FFT-based sinc resampling to shift pitch by -0.80
semitones. It processes a complete phrase at a time. Synthesis and rendering
both take time. The repository includes no voice model or speech service.

### Measure the layers

For this step alone, install `python3 -m pip install '.[avatar]'`. The
[validator](scripts/validate_parts.py) reads the PNGs without changing them.
It checks canvas size, transparency and coverage, measures bounding boxes
and alpha-weighted centroids, and derives pivots and landmarks. Sampling
32 positions along each lid gives 64 points per eye. Earlier sampling could
skip translucent end columns and produce only 60 points.

```bash
python3 avatar/scripts/validate_parts.py --output /tmp/parts_meta.json
cmp /tmp/parts_meta.json src/ravora/web/live/ray-v2/assets/parts_meta.json
```

Use `--parts` to select a directory of matching layer names. Supply
`--master` together with `--output` to compare the neutral composite with
your own reference using SSIM and mean absolute error. The default metadata
can be reproduced from the 27 public layers alone.

### Rig and drawing

The [rig](src/rig.ts) uses face depth and a tapered jaw to move layers in
parallax. A 24-step curve bends hanging hair under gravity. The bangs, chin
and upper lids cast separate shadows. Eye highlights move independently of
the iris. The [motion code](src/physics.ts) uses second-order springs.
Blinking, breathing and anticipatory movements continue as the rig blends
between [expression presets](src/presets.ts).

PixiJS v8 supplies the WebGL renderer. TypeScript and Vite build the browser
bundle. NumPy and Pillow handle signal and image processing. See the
[notices](../NOTICE.md) for artwork and library terms.

### Verify the browser bundle

With Node.js 22 and npm 10, run the following from the repository root.

```bash
npm --prefix avatar ci
npm --prefix avatar run build
cmp avatar/dist/ray-v2.js src/ravora/web/live/ray-v2/ray-v2.js
```

The build writes to `avatar/dist/` and leaves the packaged files untouched.
The [manifest](../src/ravora/web/live/ray-v2/manifest.json) covers the script,
metadata and PNGs. The pins are in the [preview](../src/ravora/ray_preview.py)
and the [example studio configuration](../examples/studio-nvenc.toml).

## Early portrait

The [November recordings](../docs/recording-history.md) show how the original
portrait handled smiles, vowel changes and jaw motion. The
[articulation notes](../docs/audio-timing.md) explain those experiments.
The original portrait assets are outside this package. The console can still
use [your own registered artwork](../docs/reproduce.md#route-the-microphone-and-playback).

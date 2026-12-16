# Operating the live studio

The studio keeps one program clock for 1080p30 video, host audio and Ray's
voice. Each publisher owns a bounded packet queue and a single RTMPS muxing
worker. The producer requests a fresh keyframe after a broken connection or
queue overflow, and each new connection gets timestamps relative to that
keyframe. The sender drops stale media and reports failed or uncertain
writes with stable error codes. The transport counters describe progress on
the sender. Use provider state and a watch player to check receipt and playout.

## Configure the mix

Use the Linux studio directory and pass `--config studio.toml`. Both destinations
use these shared controls from `[youtube_live]` for compatibility with earlier
studio configurations. The encoders remain destination-specific.

```toml
[youtube_live]
host_trim_db = 0.0
host_mic_cleanup = true
ray_reverb_mix = 0.06
bgm_tracks = []
bgm_volume_db = -24.0
```

Set `bgm_tracks` to an ordered list of your own MP3 files, relative to the
configuration file. The last track loops back to the first. An empty list
disables music. The authenticated console controls the program's host trim and
BGM volume without restarting the stream. Host trim follows auto gain. Breath
and click reduction applies to the outgoing microphone mix. Recognition and
end-of-utterance detection use the original microphone audio.

The first validated speech segment can begin on the program clock before the
streaming TTS call completes. A failed or cancelled prefix cannot produce a
successful playback acknowledgment. Subtitles use width-aware font sizing
and pagination with the word highlight tied to audio position. The Windows
reply monitor tracks numbered audio segments and buffers small delivery gaps.
It plays Ray's voice. Use the watch page to judge the complete program mix.

Use local STT with the [pinned recognizer](youtube-live.md#talk-to-ray), or enable
the cloud route explicitly with `RAVORA_API_ENABLED=true`,
`RAVORA_STT_API_ENABLED=true` and `GOOGLE_CLOUD_PROJECT` in the private environment.
Provide a valid `GOOGLE_CLOUD_ACCESS_TOKEN` locally or sign in with the Google
Cloud CLI in the service user's context. An explicit English or Japanese host
tab selects cloud recognition. Automatic language selection uses local STT.
The local recognizer applies a coarse RMS gate before its speech model and
maps compact audio timestamps back to the original capture.

## Run the studio as a Linux user service

On a systemd host, prepare `~/ray-studio` with the installed package, a
private environment and any optional `studio.toml`. Complete the destination's
setup first. Copy the user unit and scripts from the repository. The
service is opt-in and has no automatic restart policy.

```bash
repo="$PWD"
install -d -m 700 "$HOME/.config/systemd/user"
install -m 644 "$repo/examples/ray-studio@.service" "$HOME/.config/systemd/user/"
install -m 700 "$repo"/scripts/ray-studio-{console,service}.sh "$HOME/ray-studio/"
systemctl --user daemon-reload
```

Use `RAY_STUDIO_HOST_MIC=dell` in a user-unit override to select the Linux
microphone. Set its ALSA device in `[developer_voice].dell_device` and give the
service user access to that device or the local audio session. The user unit
does not grant extra privileges. Keeping the service up after every login
session closes requires the host's user-manager persistence policy.

From the repository on Windows with PowerShell 7, run the following with
your own SSH alias and working key authentication. The launcher opens
or reuses a matching SSH tunnel, starts an inactive service or attaches
to the active one, authenticates to its loopback status endpoint and
opens the browser. The private console link is held in the per-user runtime
directory and expires with that session.

```powershell
pwsh -NoProfile -File .\scripts\Start-RayLive.ps1 ray-host -Destination twitch
```

Use `-Destination youtube` for an unlisted managed YouTube broadcast.
Stop a destination using its user unit on the studio host. Normal YouTube
shutdown completes the owned live event.

```bash
systemctl --user stop ray-studio@twitch.service
```

For a maintenance recovery of an already-live YouTube event, use the
[pinned event procedure](youtube-live.md#recover-the-same-live-event).
The shared publisher lock permits one publisher per studio directory.

## Send a typed comment from Windows

Open the console with the PowerShell command above. If the tab has lost its
session, run the launcher again. For a local rehearsal, open the operator URL
printed by the offline studio. [Local recording setup](youtube-live.md#start-a-local-recording)

1. Leave the microphone muted. Under the preview, type up to 1,000 characters
   into the comment field, then press Enter or click the send button. When
   composing Japanese text, finish the conversion before pressing Enter to send.
2. The status beneath the field follows your submission from acceptance through
   reply preparation to playback completion. If the request times out, leave the
   text intact and resend in the same tab. The console reuses the submission ID.
3. Use the reply monitor to listen on Windows. During a broadcast, Ray answers
   on program audio with on-screen reply captions. Typed comments go straight
   to the host queue, bypassing speech recognition and the platform chat. The
   viewer chat panel shows messages received from the platform.

## Start a recording take

Use **Start a new take** beside the typed-comment field in the authenticated host console. The displayed take number advances when the server accepts the change. A pending host reply must finish first. The same button can retry an uncertain request without starting a second take.

Within a take, Ray can use earlier played host turns and eligible notes whose sources all belong to that take. A new take leaves the stream running and preserves previous turns in the local database. Viewer comments continue on their own conversation path. [HTTP, migration and recall tests](../tests/test_studio_takes.py)

## Let Ray banter with the host

If the host says, "I added five more buttons. Give me a hard time,"
Ray can tease the design. When the host says, "Enough," the next question
about button placement should get a practical answer. A viewer using the
host's display name cannot lift the stop. The example describes the intended
behavior. The exact wording varies.

For a studio with live reply profiles, add this section to the local
configuration passed to `--config`. Use your own on-air alias.

```toml
[developer_voice]
operator_name = "Alex"
cohost_variant = "D"
reversal_pause = true
```

- The default is A. D enables host banter and the stop state. It requires a
  configured name and a verified host turn. The studio accepts A and D.
  Changing the alias in a viewer comment cannot create a host turn.
- A clear stop persists across takes in the same program. Only an explicit
  invitation from the host can lift it. The live reply has a private intent
  and tone field. Those fields never become speech or captions.
- When the host asks about a past event without any supporting history,
  Ray asks for a hint. Unrelated past material can still lead to a mistaken
  answer.
- A played joke can be used briefly for a follow-up. The playback record
  stays auditable. The `cohost_bit` flag keeps affected turns out of normal
  history, factual recall and relationship updates. It also covers stops
  and corrected answers, so it cannot count jokes.
- The optional pause applies to a specific Japanese exchange in the Ray v2
  local voice path. If the host asks to time Ray and she agrees, then turns
  the timing challenge back on the host, the second clip waits for 350 ms
  from the end of the first clip. Time spent waiting for synthesis counts
  toward that interval. The setting does not force the line.

Run the fictional checks from the repository root. The media test uses the
`youtube-live` extra, a fixed model response and synthetic tones. It checks
the timing and the playback acknowledgement, without measuring model
quality or microphone latency.

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p 'test_cohost*.py'
PYTHONPATH=src python3 -m unittest discover -s tests -p 'test_profile*.py'
```

### Review fictional material offline

The [review tool](../scripts/profile_review.py) uses a separate, unencrypted
SQLite file in a private directory on a POSIX system. It reads JSON from
standard input. Use a new temporary directory for this example.

```bash
review_dir=$(mktemp -d)
python3 scripts/profile_review.py --state "$review_dir" --owner demo add <<'JSON'
[{"key":"08-01","section":"Projects","topic":"Sound","label":"FACT","text":"I made a shaker from a paper cup."}]
JSON
python3 scripts/profile_review.py --state "$review_dir" --owner demo candidates COHOST
python3 scripts/profile_review.py --state "$review_dir" --owner demo scope 08-01 COHOST
python3 scripts/profile_review.py --state "$review_dir" --owner demo candidates COHOST
python3 scripts/profile_review.py --state "$review_dir" --owner demo scope 08-01 PENDING
```

The first candidate list is empty. The second contains the item ID and
label only. The final command revokes that scope. The `section` command
prints private text, so keep it off screen. Each owner's new items and
revisions to Ray's separate impressions start pending.

The studio never opens this review database. A dedicated rehearsal must
explicitly bind a [summary selector](../src/ravora/profile_dialogue.py)
to a recording take. For owner data it checks the owner, scope and
confirmed fact status again, and requires a separate approval for sending
the summary to a model. Only one matching summary of up to 100 characters
can be attached. It has a three-minute reuse delay. No owner records or
approved summaries ship here. See the [fictional rehearsal tests](../tests/test_profile_dialogue.py)
for the explicit setup and revocation checks.

## Read live telemetry

The card beside the preview follows the newest viewer or host input in the
current session. On narrow screens it sits below the preview. A new input
starts with its own empty timings. Spontaneous turns do not replace the card.
The status under the comment field continues to track the host submission even
when the card switches to a new viewer comment.

| Console reading | What it measures |
| --- | --- |
| Comment received | Studio receipt time in JST. |
| First model response | Elapsed time from generation start to the primary text model's first response. An authored reply has its own label. A dash means no measurement is available. |
| First audio chunk | Elapsed time from generation start to first PCM or first ready audio chunk. If only the buffer timestamp is available, the row changes to **first buffer ready** and uses receipt as its starting point. |
| Program speech onset | Time from receipt to the first audible Ray frame written to the program. Green means at or below 1.800 seconds. Amber means above it. The comparison uses the underlying measurement before rounding the display to three decimals. |

These stages have different starting points. Read the last row directly for
end-to-end studio latency. Playback completion is a separate status. A Twitch
or YouTube viewer can hear the reply later because of delivery and player
buffering. Session start is shown in JST. Checkout revision, running release
and host hardware show a dash when the process cannot supply them.

For typed input, the console also estimates elapsed time from the browser submission to program speech using a measured clock offset. The server records its own receipt separately. A missing client clock sample leaves the browser interval unknown. Both measurements end at the program audio output.

## Read the console and verify delivery

[Per-broadcast observations, the public dashboard and its offline reproduction](studio-observations.md) cover first commenters, viewer counts, reply timing and API usage across sessions.

The operator page samples FPS, encoded and sent rate, queue occupancy and
errors. Its API view counts dispatched calls, duration, characters and
reported tokens for the current session. A missing provider usage field is
displayed as unknown. These are local observations. Compare an advancing
sender counter with the provider's live/ingest state and inspect the watch page.

In a local reproduction, use synthetic input to compare the developer and
studio milestones. The report command reads a local SQLite file supplied
by the operator and outputs aggregate timings only.

```bash
python3 -B scripts/compare_voice_paths.py
python3 -B scripts/report_voice_latency.py state/conversation.sqlite3 --limit 60
```

One synthetic check of the public port measured 627.4 ms from turn start
to program audio with complete-WAV buffering and 366.3 ms with progressive
PCM. The two runs used the same generated input and synthetic TTS packet
cadence. This comparison exercises the local path. It does not estimate
network or provider latency.

The historical observations appear in the
[YouTube operations record](youtube-live-operations-20261124.md) and the
[Twitch operations record](twitch-live-operations-20261124.md). They distinguish
encoder progress, provider status, program audio and viewer playback.

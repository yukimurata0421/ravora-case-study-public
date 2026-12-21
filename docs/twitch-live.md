# Ray on Twitch

The Linux studio can send its video, burned-in captions, Ray's voice and the
host microphone to Twitch over RTMPS. The Twitch profile uses 1080p30 H.264
at 4.5 Mbps with a two-second keyframe interval and 48 kHz stereo AAC at
128 kbps. Start one publisher per studio directory. Both cloud destinations
use the same conversation and memory database. Viewer history is keyed by
platform and account.

The [scheduled broadcast and observation guide](studio-observations.md#scheduled-twitch-shows-and-prepared-replies) covers the weekly slots, market sampling, welcome pin and overlapping reply preparation.

See [bilingual GPU speech and the k3s player observer](twitch-local-tts.md) for voice setup, fallback settings and observed reply times.

## Scheduled article readings

The scheduled studio can prepare a reviewed article in the language of the slot.
Enable `world_topics.enabled` and `world_topics.article_reading` in the studio
TOML, then set `twitch_live.conversation_series` and the preparation socket for
that language. The [example configuration](../examples/studio-nvenc.toml) keeps
these options off. Its example collection hours are 11:00 and 19:00 JST.
Google Trends can run with a zero X budget. X collection requires a bearer token
and a positive monthly allowance.

Start a dedicated local speech worker for the primary preparation socket. A
second optional preparation worker can synthesize the next chunk while the first
is busy. Give each worker its own Unix socket, separate from viewer speech.
The studio can use the primary worker alone if the second one is unavailable.

The title appears with the first audible chunk. Between articles, the previous
title stays visible as **Last topic** until the next article is heard. When chat
interrupts the reading, the stage feed exposes `resume_topic` with the article
URL and the one-based source sentence for verbatim text. A sentence advances at
its last encoded chunk. Interrupting it earlier replays it from the beginning;
a completed sentence resumes at its successor.

From a checkout with the studio extra installed, run
`python -m unittest discover -s tests -p test_world_topics.py` to exercise the
stage feed, a delayed speech chunk, comment priority and the resumed audio with
synthetic inputs.

For longer English segments from US X trends, see [English trend features for Ray](english-trend-features.md).

## News and audience participation

The [19:00 JST program](participation.md) opens with edited news. Ray then
ranks everyday items on a board. A viewer can ask for a ruling during this
part of the show. The [example settings](../examples/news-tier.toml) enable
this sequence for an existing scheduled studio.

The [catalog](../src/ravora/desk_catalog.py) and [starter prompts](../src/ravora/desk_topics.py)
provide 105 boards of ten items and 516 fictional cases. The program adapts
item and activity categories from the Statistics Bureau of Japan's
[Family Income and Expenditure Survey](https://www.stat.go.jp/data/kakei/5.html)
(2023 to 2025 averages) and [2021 Survey on Time Use and Leisure Activities, Questionnaire A](https://www.stat.go.jp/data/shakai/2021/pdf/qua.pdf),
and question 2, follow-up 3 of the Agency for Cultural Affairs'
[2024 survey on the Japanese language](https://www.bunka.go.jp/tokei_hakusho_shuppan/tokeichosa/kokugo_yoronchosa/pdf/94433201_01.pdf).
The cases, comparisons and rankings are original to the show. The surveys
are editorial references. The studio does not fetch them at runtime.

## Configure the channel

Install the studio and prepare the private working directory as described in
[the live studio guide](youtube-live.md). Put the Twitch stream key in
`TWITCH_STREAM_KEY` in the private `.env` with mode 0600. Use the default
Twitch ingest endpoint or set `TWITCH_RTMPS_URL` to the secure Twitch ingest
template with the final stream key placeholder removed. Set the title,
category and stream language in the Twitch Stream Manager.
[Twitch ingest reference](https://dev.twitch.tv/docs/video-broadcast/reference/ingest/)

For chat, install the Twitch CLI on the Linux studio host and configure your
own Twitch application. Authorize the broadcaster's account in a browser
using the URL shown by the CLI. The client uses the CLI credentials of the
Linux user running the studio and keeps refreshed grants in a private
`state/twitch/oauth.json` file.
[Twitch CLI device authorization](https://github.com/twitchdev/twitch-cli/blob/main/docs/token.md#device-code-flow)

```bash
umask 077
twitch configure
twitch token --user-token --scopes 'user:read:chat' --dcf
```

Ray subscribes to chat messages and individual deletions through EventSub.
Replies appear in the stream's audio and captions, with the language chosen
from each English or Japanese message. The host language tab continues to
control microphone conversation and supplies the fallback for ambiguous chat.
Set `TWITCH_CHAT_ENABLED=false` for a stream with host conversation alone.
[Twitch EventSub WebSocket lifecycle](https://dev.twitch.tv/docs/eventsub/handling-websocket-events/)

A second, read-only IRC connection can receive chat during an EventSub handoff.
To opt in, run `ravora-twitch-schedule authorize-irc` and grant `chat:read` for the
same broadcaster. Both routes share a bounded inbox and deduplicate the provider
message ID. Deletions apply across routes, including a deletion that arrives before
the corresponding message. If both connections are down, messages during that
interval may be lost. The operator status identifies which route is reading.
[Twitch receiver](../src/ravora/twitch_chat.py) · [IRC tests](../tests/test_twitch_irc.py)

## Chat review and playback recovery

EventSub and IRC put chat and deletions into a shared queue of up to 64 events.
When the queue fills, the readers wait for space. The
[background writer](../src/ravora/twitch_intake.py) reuses a SQLite connection
and waits up to 4 ms to group up to eight events before taking a write lock.
With the built-in moderation policy it reads duplicate IDs, blocks and recent
activity in batches, applies decisions in order and writes consecutive
rejections together. A deletion splits the batch so subsequent decisions use
the updated history. Accepted messages still need individual queue and viewer
updates on the worker.

The program can pick up a reply after the transaction commits. A batch that
only records blocked posts leaves the on-screen chat alone.
[Queue tests](../tests/test_twitch_intake.py) · [Response rates](studio-observations.md#read-a-studio-database)

Ray screens incoming messages for short bursts from the same account. A sustained incident can enter the review queue. To send bounded, redacted excerpts to the configured review provider, enable `chat_provider_review = true` under `[twitch_live]` in the studio TOML and enable cloud calls. Review dispatch uses the scheduled budget. The operator can inspect an incident with `ravora-twitch-schedule moderation-list` and `moderation-show --incident ID`. A durable local block requires `moderation-approve --incident ID`, a spam verdict and matching, unexpired evidence. These commands affect Ray's intake for that channel. [Review tests](../tests/test_twitch_moderation.py)

Scheduled startup retries transient preflight failures under the original slot claim. Opening the media writer ends eligibility for a startup retry. During an established slot, a reconnect can leave the sender writing while the public player stays offline. Set `RAVORA_TWITCH_PLAYER_CLIENT_ID` to a public web-player client identifier in the environment or the private studio `.env` to enable the playlist check. The studio checks the configured channel, the media generation and repeated offline observations before reopening the writer. Unknown player responses leave the current writer running. [Preflight tests](../tests/test_twitch_prestart.py) and [playback recovery tests](../tests/test_twitch_playback_recovery.py)

## What viewers see in chat

The topic board shows a bilingual question and suggested starters while chat is empty.
Scheduled Twitch slots rotate the topic banner every two hours using the slot's
start time and language. When a new comment arrives while Ray is speaking, the
reply target keeps its blue `REPLYING` badge and the new comment appears below
it. Both fit beneath the banner even when six comments are available. The
compositor gives these two cards up to two lines each, then fits recent history
in the remaining space and draws the cards in arrival order. The encoded program
and the browser preview share this layout.

During the November 28, 2026 live check, the broadcaster sent two labeled
comments. The Twitch viewer feed showed both beneath the topic while Ray
answered the first, then showed the reply badge move to the second.
A 100-second recording spanning the update and both replies decoded continuously
through 3,000 video frames and 4,687 audio frames. The six-card case is covered
by the offline test below.

To reproduce the layout, install the media dependencies and fonts in the
[studio installation guide](youtube-live.md#start-a-local-recording), then run
these tests from the repository root.

```bash
PYTHONPATH=tests python -m unittest \
  test_youtube_live.LiveTests.test_busy_chat_draws_reply_target_and_latest_below_topic \
  test_youtube_live.LiveTests.test_slot_topic_reaches_the_rendered_program_frame
```

## Select the H.264 encoder and start

The default Twitch encoder is `libx264`. Add this section to your local
`studio.toml` to use NVIDIA NVENC.

```toml
[twitch_live]
video_encoder = "h264_nvenc"
```

Run the configuration check in the private studio directory. It reports key
presence, the selected encoder and whether the CLI configuration exists.
The check opens neither a device nor a network connection.

```bash
.venv/bin/ravora-youtube-live --publish-twitch --config studio.toml --check
```

The next command starts a real Twitch broadcast for 300 seconds. Provide the
conversation credentials and follow the [microphone setup](youtube-live.md#talk-to-ray)
if you are using a microphone. Open the operator URL and wait for the chat
indicator to show **Connected** before posting a test message.

```bash
RAVORA_API_ENABLED=true .venv/bin/ravora-youtube-live --mode cloud \
  --publish-twitch --config studio.toml --port 8793 --seconds 300
```

On Windows, PowerShell can forward the port and open the console when the
studio emits its operator URL. Replace `ray-host` with your SSH alias.
Append `--dell-mic` to the remote command if you configured the Linux host
microphone. Ctrl+C ends the foreground studio session.

```powershell
ssh.exe -tt -o ExitOnForwardFailure=yes -L 127.0.0.1:8793:127.0.0.1:8793 ray-host 'cd ~/ray-studio && RAVORA_API_ENABLED=true .venv/bin/ravora-youtube-live --mode cloud --publish-twitch --config studio.toml --port 8793 --seconds 300' |
    ForEach-Object {
        if ($_ -cmatch '^Host console URL: (http://127\.0\.0\.1:8793/#[A-Za-z0-9_-]{43})\s*$') { Start-Process -FilePath $Matches[1] }
        else { $_ }
    }
```

The summary in `.runtime/twitch-live-*/summary.json` identifies the encoder,
Twitch destination, chat state, local playback and transport counters. Check
Twitch Stream Manager and the watch player for delivery. The
[operations record](twitch-live-operations-20261124.md) shows how a real
reply was timed at both the sender and the player.

To send Ray a typed host comment or read the latency card, see the
[operator console guide](studio-operations.md#send-a-typed-comment-from-windows).

For continuous publishing and reopening the same operator screen, use the
[user-service setup and Windows launcher](studio-operations.md#run-the-studio-as-a-linux-user-service).

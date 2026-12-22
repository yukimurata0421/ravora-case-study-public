# From Japanese news to a live tier board

A viewer says they ate two bags of chips yesterday. Ray replies in chat. The
same viewer asks for a ruling on that snack and gets a verdict card. They can
appeal once within two minutes. A different viewer cannot appeal for them.

![A fictional viewer asks for a ruling on two bags of chips](media/ray-desk-v2/participation-verdict.png)

These cards come from the [v2 desk](../avatar/README.md#ray-v2) demo.
The [v3 room](../avatar/README.md#ray-v3-room) places the discussion on
boards inside the scene.

## Replay that exchange offline

From the repository root in a fresh Python environment, run

```sh
python3 -m pip install .
ravora-desk-preview --date 2026-12-15 --minutes 3 --demo
```

The demo routes six messages from one fictional participant. Expect one initial
verdict, one appeal and four messages routed to chat, including a second appeal.
The preview prints the participation script in Japanese and skips generating
ordinary replies. It uses local decisions and a simulated clock. It needs no
streaming account, provider key or live feed.

To draw the same cards used by the compositor, install a Japanese font such as
Noto Sans CJK and use a new output directory.

```sh
python3 -m pip install '.[youtube-live]'
ravora-desk-preview --date 2026-12-15 --minutes 9 --demo --cards preview-cards
```

![The finished five-minute cleaning board. Photos rank last and folding clothes ranks first.](media/ray-desk-v2/participation-tier.png)

The two images come from that replay. The first board has ten chores. The
highlight marks the latest placement. The preview estimates speech duration
from the local script. Its clock does not measure synthesis, delivery latency
or a live show's running time.

## What controls the program

| Part of the two-hour slot | Planned time | Transition |
| --- | ---: | --- |
| [Japanese news](japanese-news-editing.md) | 50 minutes | Finish the current story with up to three minutes of grace, then switch between turns. |
| Tier boards | 60 minutes | Rank one item at a time, handle objections and accept up to two viewer additions per board. |
| Viewer cases during the boards | 10 minutes | Charge elapsed response time to the slot. After the budget runs out, finish pending cases and allow eligible appeals. |

With no cases the boards can use the full remaining 70 minutes. Without a news
reader the program can go straight to the board. A reader waiting for playable
copy or a background voice has a 45-second wait limit. Chat stays open through
the transition. While the news is on, even a request for a ruling goes to chat.

[DeskShow](../src/ravora/desk_show.py) owns the board, remaining items, rank
choices, appeals and time budget. It reserves room for at least one S and one F
among the original items. A model can propose a rank and give reasons. The
[review pass](../src/ravora/desk_tier.py) can refine the explanation. A local
script covers rejected or unavailable decisions. An explicit request such as
`!judge` followed by a space and a case can open a verdict. The
[message rules](../src/ravora/desk_show.py) also accept Japanese requests.

The [player](../src/ravora/live_program.py) checks the turn, speech chunk and
announcement text. It commits a placement only after the encoder accepts the
last frame of an audible announcement. Silent or interrupted stamps do not
count. The [topic history](../src/ravora/desk_bank.py) stores played topics
and case airtime for recovery. It omits the viewer's message and identity.

## What viewers hear

In `news_tier`, the first item on a board explains how to dispute a rank
and request a verdict. Once the case budget is spent, the invitation covers
objections only. The preview above uses the shorter standalone board mode.

For regular items the target is 30 to 40 seconds of speech. Below an
estimated 34 seconds, the editor can add a different reason for the verdict
if one is available. There is one draft and one review. Actual speech can
run shorter or longer. The writer can express a preference without claiming
to have owned or used the item. The last three played verdicts help the
writer vary recurring phrases while the board contains only stock items.

Where the distribution permits, regular ranks stay within two steps of the
editorial starting rank. The review checks whether the reason supports the
rank. Comparisons to earlier picks must match items already announced on
this board. A viewer submission or an appeal has its own decision path.

### When Ray leaves time for a reply

In `news_tier`, Ray switches to the right column for 180 seconds after
finishing an audible reply to an individual viewer. Silent, interrupted,
deleted and group replies do not qualify. The clock for the next question
starts when the previous question plays. Chat can still interrupt a wait.

| Timing in seconds | No recent reply | Recent reply |
| --- | ---: | ---: |
| Minimum interval before preparing a news question | 180 | 60 |
| Minimum interval before preparing a board question | 120 | 45 |
| Wait after a news question | 6 | 15 |
| Wait after a regular item with a question | 6 | 12 |
| Wait after a regular item without a question | 3 | 6 |
| Wait after completing a board | 10 | 24 |

With fewer than 46 seconds left, Ray holds new automatic rankings. In the
last 24 seconds Ray can recap the highest announced stock item on the current
board and say goodbye. A short window allows just a greeting, and under five
seconds the player skips it. Viewer replies take priority. A silent or
interrupted goodbye stays incomplete and never changes a rank.
The [playback tests](../tests/test_desk_show.py) cover these cases.

## Prepare a scheduled slot

Merge the [example settings](../examples/news-tier.toml) into `studio.toml`
in the scheduler's working directory. Preserve any other scheduled hours you
use. The program selector applies to the Japanese 19:00 JST slot. Leaving
`ja_program` unset keeps the original program. The separate `judge` and
`hybrid` modes can run stock cases. Choose `news_tier` for viewer cases only.

Scheduled playback needs the live studio dependencies, a configured reading
voice, local music and operator credentials. Enable character speech and
initiatives, set `RAVORA_CHARACTER_MAX_INITIATIVES=-1` and allow at least six
speech chunks with `RAVORA_MAX_SPEECH_CHUNKS`. The example contains no music,
credentials, local voice image or service installation.

The following commands are for an operator with a private state directory
and provider settings. Preparation can make network requests and incur model
charges. Run it ahead of the slot, for example at 15:00 JST. Use the same
state directory as the scheduler.

```sh
python3 scripts/prepare_japanese_news.py --config studio.toml --state state \
  --account-db state/conversation.sqlite3 --env-file "$RAVORA_ENV_FILE" --hour 19
python3 scripts/check_ja_slot_ready.py --config studio.toml --state state --hour 19
```

The [source selector](../src/ravora/desk_sources.py) can use the Japanese
Google Trends feed during preparation. Only matches to curated terms affect
the lineup. X polling is off in the example. A missing feed or zero matches
still leaves a local catalog. A 429 defers the next attempt and honors a
longer Retry-After. A 404 or 410 holds the source for a day. The poll ledger
survives process restarts.

The readiness report separates the board inventory from news coverage and
distinguishes measured speech from estimates. For `news_tier`, each topic
counts once. The news total excludes `timing.optional_exchange_minutes`,
the time reserved for optional questions and answers. Each entry in
`timing.planned_features` gives `body_seconds` and the number of chunks
whose durations were estimated (`estimated_chunks`). The `stories.deep`
count describes the plan. It cannot establish how many features played or
how many lasted five minutes. A news shortfall produces a nonzero exit code. The [local receiver test](../tests/test_twitch_prestart.py)
advances a fictional slot across the boundary and decodes both audio and video
from a single file. It does not verify delivery to a public player.

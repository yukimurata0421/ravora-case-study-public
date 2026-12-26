# How Ray answers a comment about an earlier story

A viewer asks about the previous story just as Ray starts a new one.
The script alone cannot tell us how much the viewer could have heard.
The studio checks playback records up to the time the comment arrived.

## Trace the decision

1. The [comment checks](../src/ravora/llm/public.py) verify the session,
   the public comment, the viewer’s participation setting and the text that
   may leave the studio. A [privacy command](../src/ravora/twitch_privacy.py)
   such as `!ray-off` has a separate path. The checks reject a number of
   sensitive text patterns. They cannot guarantee anonymity.
2. The [story lookup](../src/ravora/air_reference.py) looks back eight
   minutes, across up to six stories. It keeps a blank position when
   playback is unconfirmed. If the second story has no confirmed audio,
   a request for that story must not silently select the first one.
3. An explicit reference can select a story directly. For a less direct
   comment, the [integration tests](../tests/test_air_reference_live.py)
   show how a single classification can cover the reaction and the topic.
   The answer can use only a confirmed excerpt. A weak match is a reason
   to leave the reference unresolved.
4. Before a paid generation attempt, the [budget check](../src/ravora/luna_budget.py)
   reserves its estimated cost against the previous 60 minutes, previous
   24 hours and the overall limit. Retries also consume capacity. The
   [allocation tool](../scripts/check_luna_budgets.py) reads previous
   development spending separately. Treat a reservation with an unknown
   outcome as spent until it can be reconciled.
5. Inspect the [reply tests](../tests/test_luna_live.py) alongside
   [speech history](../src/ravora/ray_speech.py). A prepared line,
   an audio clip and a confirmed playback are distinct events. A playback
   acknowledgement still cannot prove a particular viewer heard the reply.

For a longer news segment, compare [the Japanese perspective examples](../src/ravora/news_angles_ja.py)
with [how the studio scores recent choices](../src/ravora/ray_perspectives.py).
The script must support the proposed angle with the supplied evidence.
A recent failure can reduce the priority of a pairing without banning the
topic. See the [attribution](../NOTICE.md) for the framing categories.

## Try the checks locally

From the checkout, [install the media extras](reproduce.md#installed-package)
and run these small groups. The tests provide their own inputs. They need
neither channel credentials nor a microphone.

```sh
python3 -m unittest discover -s tests -p 'test_air_reference*.py'
python3 -m unittest discover -s tests -p 'test_luna_live.py'
python3 -m unittest discover -s tests -p 'test_ja_delivery.py'
node --test tests/check_media.mjs
```

In the [offline console](reproduce.md#optional-browser-console), select
Japanese to see **Pauses and replies**. Ray follows pauses, then uses
the final transcript for word-based expressions. A change of language
hides the controls. With a compatible microphone route, speaking again
while Ray prepares a response can cancel that response. Interrupting
playback requires echo cancellation or headphones. The offline tone
tests the playback path. It cannot measure real answer quality or latency.

For a separate local practice exercise, inspect the
[twelve fictional prompts](../examples/cohost-ten-minutes.txt) with
`python3 scripts/record_cohost.py --ten --list`. This command only prints
the script. Actual recording requires an explicit device and private
directory outside the checkout. Keep recordings and labels private.

## When output stops

The [output monitor](../src/ravora/ja_delivery.py) observes packet and
byte counters. It allows four seconds for a closed output and 100 seconds
for loss of progress under continuous observation. Gaps in monitoring
break the observation window. A quiet point in a conversation by itself
does not establish a delivery failure.

The monitor can report a confirmed stop to its supervisor. The operator
must connect the supervisor to local alerts and verify that the destination
is offline, the session agrees with the database and the recovery rules
permit another attempt. This checkout ships no active schedule, deployment
configuration or alert destination. To test changes to the database, use
the [isolated storage rehearsal](storage-rehearsal.md).

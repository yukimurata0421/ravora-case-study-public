# Editing commentary for Japanese news

A rejected paragraph can contain a useful question. Consider a report about a
weekend bus trial. A generic message of encouragement adds little. A better
observation is that weekend passenger counts tell us little about weekday rush
hour demand. The editor can make that point without inventing passenger counts
or claiming that Ray took the bus.

The optional [evening program](participation.md) uses this editor for its
opening news segment. It checks news coverage separately from the tier boards
that follow.

## How a paragraph reaches playback

1. The [news desk](../src/ravora/japanese_news_desk.py) groups reports about the
   same event. The [evidence checks](../src/ravora/japanese_news_evidence.py)
   compare up to ten sources and assign distinct supporting details to chapters.
2. During preparation, the [editor](../src/ravora/japanese_news_radio.py) reviews
   commentary in the context of the reporting and earlier stories. Serious harm
   can put an article on hold. Sensitive stories can run as reporting alone.
3. The [rewrite pass](../src/ravora/japanese_news_rewrite.py) keeps the recorded
   reason for a local rejection. If an earlier review omitted the reason, it
   diagnoses the problem from the draft and evidence. It can drop the paragraph
   or try a new angle supported by an established fact or unused source.
4. A separate review checks the revision alongside the accepted material.
   A new source needs its own checked report. A failed revision stays out.
   The [bank](../src/ravora/japanese_news_bank.py) stores the decision for the
   edition so playback can reuse it without asking for another rewrite.

A seat price alone gives no evidence of a better view. A claim about the view
needs support for that particular seat, including any restrictions. The
[editor](../src/ravora/japanese_news_edit.py) checks optional questions and
their answers against the accepted reporting. If either fails, both lines
and their playback times leave the plan together. Independent reporting can
still run. A safety hold can stop the whole story.

### Planning a feature

The desk can review a new angle if unused reporting is available and the
estimated body is shorter than the requested duration or six minutes,
whichever comes first. It leaves a shortfall visible when there is no new
material to add. The [readiness report](participation.md) separates the
news body from optional exchanges.

During playback, the selector gives available features priority around
minutes 10, 24 and 38 of the news segment. It can move past a short
introduction to reach an article. It uses the remaining measured speech
when deciding when to prepare the next story. These targets do not
guarantee a start time or a minimum duration.

### When a comparison adds information

A comment that joins two percentages from earlier sentences can repeat the
report even when it changes the wording. The [quality check](../src/ravora/japanese_news_quality.py)
looks across sentences, including when the editor reads a saved draft.
A comparison that explains a difference in the groups surveyed can still
add information. The editor also screens for unsupported claims of fault.
These wording checks can miss short paraphrases or remove useful context.
The [examples in the tests](../tests/test_japanese_news_radio.py) show both
repetition and comparisons that survive review.

## Run an offline check

After [installing the package](../README.md), run these tests from the repository
root. They use synthetic stories, local temporary databases and scripted answers.

```sh
python3 -m unittest discover -s tests -p 'test_japanese_speech.py' -v
python3 -m unittest discover -s tests -p 'test_japanese_news_rewrite.py' -v
python3 -m unittest discover -s tests -p 'test_japanese_news_radio.py' -v
```

If you already have a prepared bank, the [coverage check](../scripts/check_ja_slot_ready.py)
can inspect it without fetching articles or requesting speech. Set `STATE` to
the directory containing `ja-news-bank.sqlite3` and `SLOT_DATE` to the Japanese
calendar date in `YYYY-MM-DD` form.

```sh
python3 scripts/check_ja_slot_ready.py --state "$STATE" --date "$SLOT_DATE" --hour 19
```

The check uses `conversation.sqlite3` in that directory unless you pass
`--account-db`. It counts a measured chunk only when the text, slot and voice
profile match a valid stored duration. It estimates missing durations and counts
unreadable stories separately. The default 90-minute threshold uses the combined
total. Check `measured_chunks`, `total_chunks` and `estimated_minutes` before
treating a result as measured speech time.

Live [preparation](../scripts/prepare_japanese_news.py) fetches articles and can
incur model charges. It uses the operator's budget ledger. The optional
`--measure-voice` step requires the media dependencies and a configured local
GPU voice. Neither command starts a broadcast.

## What changed in a paired replay

A development replay kept 46 stories in the same order. It used saved source
material for 37 and reconstructed the other nine from their reported facts.
One story was held and six ran without commentary in the revised edition.
The editor retained 120 approved paragraphs and added 29 across 14 stories.

| Measure | Before rewrites | After rewrites |
| --- | ---: | ---: |
| Article speech, including questions and answers | 72 min 52 s | 90 min 52 s |
| Commentary alone, including self-answers | 40 min 40 s | 56 min 22 s |
| Repeated commentary within stories | 0.0000% | 0.0900% |
| Repeated commentary across stories | 0.1356% | 0.1867% |

Durations come from synthesized audio. They exclude greetings, chat, waits and
music. The overlap measure counts repeated normalized ten-character sequences,
once per utterance within a story and once per story across the edition. Names
can count as repeats and paraphrases can go undetected.

Of the 14 stories with additions, 13 had commentary in both versions. A blind
text comparison with the presentation order reversed for a second pass favored
seven revisions and five originals, with one tie. The same model wrote and
judged the material. The longer script cleared the duration target, but repeated
more text. This comparison cannot establish listener preference or live uptime.
The public tests use fictional inputs. The replay sources and recordings stay
private.

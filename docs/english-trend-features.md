# English trend features for Ray

The English studio can turn a fresh US X trend into a five to ten minute feature. The publisher supplies the story. Ray explains the evidence and spends about one fifth of the spoken words on a detail that caught her attention, a preference, or a question the record leaves open.

## Studio setup

Enable scheduled article reading, the conversation series and a dedicated English preparation voice as described in the [Twitch studio guide](twitch-live.md#scheduled-article-readings). Under `[world_topics]`, set `in_depth_en = true`, use `en_x_region = "US"`, and set a positive X allowance. Supply the X bearer token through the existing operator environment. The default `slot_topic_goal` is 10 distinct completed subjects. The example keeps paid collection and live features off. [Example configuration](../examples/studio-nvenc.toml)

## What reaches the microphone

1. The collector reads up to 50 candidates from the latest successful US X poll within four hours. A BBC or ESPN report, Xbox Wire announcement, or another supported publisher record has to identify the same subject. Ambiguous names stay out. Several names for the same event lead to one feature.
2. The writer drafts a report and a separate spoken reaction for each angle. An independent editing call receives the paragraph, its proposed reaction and the cited evidence. The editor can correct a passage, trim an unsupported sentence or drop a paragraph. New material goes through the same review.
3. The preparation voice renders the approved paragraphs. The selector drops repeated sentences and admits whole paragraphs with at least 300 seconds of measured body audio. The complete feature, including the spoken source credit, must fit within 600 seconds. Ray's tagged passages must account for 15–25% of all selected spoken words, including the credit in the denominator.
4. The studio plays those measured clips. The topic counts when the studio writes the final audio chunk of the final unit to the encoder. The completion key is stored by slot and language and survives a process restart. Unconfirmed trends and source credits alone earn no completion. The target can be missed if too few stories qualify.

## Implementation record, December 8, 2026

A development recording used an ESPN game record matched to US X rank 23. Nine approved paragraphs explained Tampa Bay's 20–12 win over the Los Angeles Chargers. After discussing Tampa Bay's 34:13 possession time, Ray said, “I prefer seeing that kind of clock control over high-risk plays.” The next paragraph asked how much pressure the quarterback faced on his two interceptions. [ESPN game record](https://www.espn.com/nfl/game/_/gameId/401873101/chargers-buccaneers)

| Measure | One recorded feature |
| --- | ---: |
| Body | 753 words, 5 min 18.02 s |
| Source credit and body | 778 words, 5 min 31.03 s |
| Tagged as Ray's reaction after editing | 145 words, 18.6% |
| Classified as a specific personal reaction on rereading | 134 words, 17.2% |
| Classified as reporting or analysis on rereading | 644 words, 82.8% |
| Exact repeated body sentences | 0 |

The manual review counted an eleven-word general observation about kicking as analysis. The sample also repeated the date and publisher in several paragraphs. These numbers describe one development recording. The public tests use synthetic publisher responses, editorial decisions and local audio to exercise the scheduled preparation and completion paths offline. [Integration test](../tests/test_conversation_series.py) · [Publisher fixtures](../tests/test_english_trend_features.py) · [Editorial tests](../tests/test_news_followup.py) · [Public validation record](../publication/validation.json)

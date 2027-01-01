# Following a turn through Ray

[Case study](../case-study.md) · [First split](../history/2026-12-30-ray-next.md) · [January update](../history/2027-01-01-ray-modules.md) · [Interactive import map](ray-next-dependencies.html)

When a speaker pauses, Ray may begin drafting a reply. The speaker can still
continue, change the question or cancel it. The input, the draft and the audio
therefore have different lifetimes. A program has one more boundary. The
encoder must acknowledge a frame before Ray can count it as delivered to the
encoder.

## A voice input

~~~mermaid
flowchart TD
    Mic[Microphone or browser PCM] --> Input[Accept packets for the current input]
    Input --> Stream[Streaming recognition]
    Stream -->|Partial transcript| Preview[Pause and draft checks]
    Preview -->|Tentative| Draft[Prepare a reply]
    Preview --> Sources[Check permitted sources]
    Sources -.-> Draft
    Stream -->|Final transcript| Turn[Claim the turn]
    Turn --> Text[Check context and prepare text]
    Draft -.->|Recheck against the final input| Text
    Text --> Queue[Bounded sentence queue]
    Queue --> Audio[Synthesize and send PCM]
    Audio --> Client[Browser playback]
    Client -->|Interrupted| Cut[Subtract the fade and find complete parts]
    Cut --> History[Save the confirmed reply text]
    Receipt --> History
    Client -->|Current token and frame count| Receipt[Confirm playback]
~~~

| If you are changing… | Start with | Check |
| --- | --- | --- |
| Capture, mute or interruption | [Microphone](../../src/ravora/voice/microphone.py) and [input](../../src/ravora/voice/audio_input.py) | A late audio packet cannot reopen a retired input. |
| Speech onset and pauses | [Capture](../../src/ravora/voice/capture.py), [endpoint](../../src/ravora/voice/endpoint.py), [intent](../../src/ravora/voice/intent.py) and [preview timing](../../src/ravora/voice/preview_timing.py) | A pause can justify preparing a draft while the input is still open. |
| Transcription or a resumed utterance | [Recognition](../../src/ravora/voice/recognition.py) and [preview](../../src/ravora/voice/recognition_preview.py) | If two drafts cover the same words, only the current draft can change the face. |
| A pause or correction | [Completion](../../src/ravora/voice/turn_completion.py), [draft](../../src/ravora/voice/draft.py) and [source selection](../../src/ravora/voice/recognition_sources.py) | Confirm the latest wording and permission to use a source before speaking. |
| Interrupted playback | [Browser](../../src/ravora/web/pcm-playout.js), [played audio](../../src/ravora/voice/played_audio.py) and [storage](../../src/ravora/storage/voice_cut.py) | Match the interrupted reply and keep complete parts up to the audible frame count. |
| A generated reply | [Text](../../src/ravora/voice/reply_text.py) and [response](../../src/ravora/voice/response.py) | Cancel the producer with its own turn. Drop late output after the token changes. |
| Optional clip | [Capture and session checks](../../src/ravora/voice_movie.py), [numeric events](../../src/ravora/voice_trace.py) and [rendering](../../src/ravora/voice_movie_render.py) | A clip belongs to one active conversation. Only accepted microphone samples and played output enter its audio mix. |
| Delayed acknowledgement | [Transport guard](../../src/ravora/voice_stream_guard.py) and [offline replay](../history/2026-12-31-voice-recording.md#when-to-stop) | A second reading must show progress on the same connection. |
| Playback and evaluation | [Session](../../src/ravora/fast_voice.py) and [evaluation](../../src/ravora/voice_evaluation.py) | A generated waveform and an acknowledgement are separate events. Evaluation records identify the split voice modules by digest. |

For example, start with `FastVoiceSession.played` if a generated answer is
missing from history. Check the turn token and the number of acknowledged
frames first. For an expression that changes after a correction, start with
`RecognitionPreview.prepare_draft` and follow the identity check on the
returned candidate.

## What survives a turn

[Turn storage](../../src/ravora/storage/turns.py) handles conversation history and
cancellation. [Retrieval](../../src/ravora/storage/retrieval.py) selects evidence
for the next question. [Encyclopedia evidence](../../src/ravora/wiki_evidence.py)
keeps its own provenance. A reference can support a claim about the world
without turning that claim into a memory of what a speaker said.

[Usage storage](../../src/ravora/storage/usage.py) tracks reservations and
settlement independently of playback. Cancelling a draft can leave a charge
even when the conversation has no new reply. [Provider selection](../../src/ravora/providers.py)
joins [fixtures](../../src/ravora/adapters/fixtures.py) or configured adapters
to the same callers. [Errors](../../src/ravora/adapters/errors.py) have one
definition so a caller can handle failures across adapters.

## A studio reply

[SpeechController](../../src/ravora/conversation.py) starts one turn. The
[history reader](../../src/ravora/turn_history.py) selects accessible evidence
and memories. The [context builder](../../src/ravora/turn_context.py) combines
them with the current conversation and character plan.
[ReplyGeneration](../../src/ravora/reply_generation.py) runs the text producer.
[Output checks](../../src/ravora/reply_output.py) split sentences and handle
pronunciation, pace and memory checks before [speech synthesis](../../src/ravora/turn_audio.py).

## A program frame

[ConversationSeries](../../src/ravora/conversation_series.py) keeps the queue
and the generation that owns it. It delegates [outline timing](../../src/ravora/program/outline.py),
[topic selection](../../src/ravora/program/series_topics.py),
[article preparation](../../src/ravora/program/series_reading.py),
[the next beat](../../src/ravora/program/series_planning.py) and
[clip synthesis](../../src/ravora/program/series_audio.py).

[LiveProgram](../../src/ravora/live_program.py) holds the program lock while
[playout](../../src/ravora/program/playout.py) chooses the next frame and again
when [delivery](../../src/ravora/program/delivery.py) receives the encoder's
acknowledgement. A prepared clip can still be interrupted. An encoder
acknowledgement alone cannot establish what a remote viewer heard.

For viewer input, trace [chat batches](../../src/ravora/chat/batch.py) and
[reply language](../../src/ravora/chat/language.py). For a story, follow the
[news source](../../src/ravora/program/news_source.py) and [event matching](../../src/ravora/program/event_match.py).
For a visual issue, check the [avatar bundle](../../src/ravora/rendering/bundle.py),
[background](../../src/ravora/rendering/background.py) and [captions](../../src/ravora/rendering/captions.py)
before the [encoder setup](../../src/ravora/program/codecs.py).

## Optional dependencies

The offline replay uses fixtures. The [package metadata](../../pyproject.toml)
lists the optional groups. The `storage` extra supplies the database and
cache clients and the library for encrypted snapshots. The `article-search`
extra supports CPU ranking with separately provisioned model files.
The `spoken-search` extra supports Japanese word segmentation.
The `nano-cuda` extra is for a separate GPU recognition environment.
Use separate environments for CPU and GPU runtime packages. The checks
in this snapshot do not require a physical GPU.

## Explore the code locally

Open the [import map](ray-next-dependencies.html) from a checkout in a browser.
The repository viewer displays the HTML source. Search for a module or paste
a path such as `src/ravora/voice/recognition.py`. The two columns show callers
and dependencies. Switch to **Top level only** to exclude imports inside
functions and conditionals.

Regenerate the map from the repository root after a source change.

~~~sh
python3 scripts/dependencies.py --summary
python3 scripts/dependencies.py --html > docs/architecture/ray-next-dependencies.html
~~~

The generator reads Python syntax without importing the package. It counts
each directed pair of modules once. Dynamic imports and browser-side calls
are outside the graph.

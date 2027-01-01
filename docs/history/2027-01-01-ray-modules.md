# Following a reply across the new modules

January 1, 2027 (JST) · [Module guide](../architecture/ray-next.md) · [Import map](../architecture/ray-next-dependencies.html) · [Local checks](../../publication/validation.json)

## Why the split matters

A speaker can interrupt Ray in the middle of a sentence. The text generator
may have finished the whole answer, the synthesizer may be a sentence ahead,
and the browser may still be playing the first words. Saving the full text
would let Ray refer to something the speaker never heard.

The [first split](2026-12-30-ray-next.md) separated voice input, replies and
program playback. This update carries the refactored development modules
into the portable package and connects the browser, playback checks and
history writer. Existing callers can still use the conversation controller,
provider types and studio entry points.

## Where to look

| Event | Responsibility | Offline check |
| --- | --- | --- |
| A speaker resumes during a draft | Check the final wording, speaker, source access and current turn before using prepared text. | [Draft transitions](../../tests/test_voice_draft_transition.py) |
| A speaker interrupts playback | Match the reply token and consumed frames. Exclude the fade when deciding which complete parts to keep. | [Playback and history](../../tests/test_voice_playout.py) |
| A question needs background facts | Keep article and encyclopedia evidence separate from the conversation. | [Reference selection](../../tests/test_jawiki_context.py) |
| A speaker asks to keep something off the record | Exclude that input from article search and memory extraction. Check who expressed a preference and whether its source is still available. | [Search](../../tests/test_article_semantic.py) · [Private memory](../../tests/test_voice_exchange.py) |
| A request has already left the process | Keep its reservation even if the draft is discarded. | [Spending checks](../../tests/test_spend_guard.py) |
| A program moves from a topic to a frame | Separate story selection, chat, layout and encoding. Count playback when the encoder acknowledges the frame. | [Program tests](../../tests/test_conversation_series.py) |

The source selection uses the development files captured at 12:18 JST on
January 1. Later edits to conversational corrections and evaluation scripts
are outside this snapshot. The package retains its own media locations,
offline fixtures, spending limits and optional dependencies. The [source map](../../publication/source-map.json)
identifies the files selected from the development tree and the adaptations
made here. The [decision records](../engineering-decisions/README.md) also
cover development experiments. The public checkout excludes deployment
configuration, monitoring receivers, private voices and transcripts, model
weights, databases and search indexes.

## What we checked

Initial runs exposed a missing source helper, tests patching functions at
their former locations and a new array-library dependency for audio already
at the output rate. The package now includes the helper, tests the extracted
functions and passes matching PCM through directly.

An additional article test exposed an opt-out phrase that the earlier
public filter missed. The updated filter rejects that phrase before lookup.
The private conversation tests also cover expired sources and preferences
that belong to the speaker. A scanner flagged a local vocabulary file digest.
The code now names the two SHA-256 constants explicitly and checks the
same file contents as before.

The browser check used test tones and decoded the exported clip. The [December recording checks](2026-12-31-voice-recording.md)
remain available with their original results.

After [installing the package](../reproduce.md), run these checks from the
repository root.

~~~sh
python3 -m unittest discover -s tests -p 'test_voice_playout.py' -v
python3 -m unittest discover -s tests -p 'test_ray_next*.py' -v
node --test tests/check_media.mjs
python3 scripts/dependencies.py --summary
python3 scripts/validate_public.py
~~~

The [validation record](../../publication/validation.json) separates the
two Python environments and their skips. These local checks do not establish
physical speaker output, model accuracy, service deployment or viewer reception.

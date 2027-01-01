# ADR-043 · Make a conversation clip an explicit choice

**Local clip export** · December 31, 2026 (JST)

## Context

Timing data can show a delayed response. Reviewing how two voices overlap
requires audio, which carries additional privacy risks.

## Decision

Let the operator start a clip for the active conversation. Mix accepted input
with confirmed browser playback. Draw numeric events on a separate canvas,
omit the transcript and avoid screen capture. Discard clips shorter than three
seconds and stop at two minutes.

## Evidence and limits

The browser test uses distinct tones for input and output. A recording of real
voices would still contain private speech even if the chart exposed no words.

## Related material

[Clip guide](../voice-evaluation.md#record-a-conversation-clip) · [Browser test](../../tests/voice_movie_browser.py)

---

[Previous · ADR-042](2026-12-31-wiki-isolation.md) | [All decisions](README.md) | [Next · ADR-044](2026-12-31-development-root.md)

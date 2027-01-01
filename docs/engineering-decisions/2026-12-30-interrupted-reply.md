# ADR-039 · Remember only the completed parts of an interrupted reply

**Monitored conversation** · December 30, 2026 (JST)

## Context

A speaker may resume while the first answer is still queued or interrupt after
hearing a few words. In both cases a complete draft would overstate what the
conversation established.

## Decision

Before playback, continue the input. During playback, match the stop report to
the old reply and the following input. Wait up to 400 ms for the report.
Subtract the fade from the consumed frames and keep the text of complete
speech segments only.

## Evidence and limits

The playback tests cover stale reports, timeouts and stops near a segment
boundary. Scheduled programs have their own frame acknowledgement rules.

## Related material

[Played frames](../../src/ravora/voice/played_audio.py) · [History update](../../src/ravora/storage/voice_cut.py) · [Tests](../../tests/test_voice_playout.py)

---

[Previous · ADR-038](2026-12-29-owner-reference.md) | [All decisions](README.md) | [Next · ADR-040](2026-12-30-gpu-stream-guard.md)

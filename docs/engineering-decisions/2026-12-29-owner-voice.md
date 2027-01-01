# ADR-036 · Prepare a reply before granting permission to play it

**Private voice sessions** · December 29–30, 2026 (JST)

## Context

A pause gives the system time to look up an article or prepare a sentence. The
speaker may still add a name, correct a date or withdraw the question.

## Decision

Allow early work on approved references. Before playback, check the final
wording, instructions, speaker, turn and source permissions. If the speaker
continues, retire any candidate that no longer matches. Preserve the cost of
work already dispatched.

## Evidence and limits

The transition tests exercise changes to a pending draft. They cannot
establish whether a person would find a particular pause natural.

## Related material

[Draft transitions](../../tests/test_voice_draft_transition.py) · [Source selection](../../src/ravora/voice/recognition_sources.py)

---

[All decisions](README.md) | [Next · ADR-037](2026-12-29-ray-next.md)

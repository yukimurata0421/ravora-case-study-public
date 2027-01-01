# ADR-046 · Prepare connections and spending estimates before the first reply

**Development experiment** · December 31, 2026 (JST)

## Context

The first question can pay the cost of opening a connection and reading usage
history before generation begins.

## Decision

After startup checks, prepare the authenticated connection without opening the
microphone or requesting a reply. Recheck any earlier spending estimate when
reserving the actual request. Keep one dispatch and the existing playback
checks.

## Evidence and limits

The spending tests exercise the reservation path with fixtures. The
first-response improvement with a physical microphone remains unmeasured here.

## Related material

[Spending tests](../../tests/test_spend_guard.py) · [Conversation tests](../../tests/test_owner_pipeline.py)

---

[Previous · ADR-045](2026-12-31-voice-observation.md) | [All decisions](README.md)

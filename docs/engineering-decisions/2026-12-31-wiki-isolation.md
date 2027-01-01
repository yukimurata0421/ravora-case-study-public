# ADR-042 · Keep encyclopedia revisions separate from personal memory

**Local reference lookup** · December 31, 2026 (JST)

## Context

An encyclopedia can explain the subject of a question. Inserting its contents
into conversation history could later attribute a published fact to the
speaker.

## Decision

Use a separate index for topic lookup. Retain the article identity and
revision with the evidence. Check relevance and freshness for the current
question. Keep personal history in the turn store.

## Evidence and limits

The tests use small examples. The public package carries the lookup code and
excludes encyclopedia dumps, indexes and conversation data.

## Related material

[Reference evidence](../../src/ravora/wiki_evidence.py) · [Context tests](../../tests/test_jawiki_context.py)

---

[Previous · ADR-041](2026-12-31-nano-b3.md) | [All decisions](README.md) | [Next · ADR-043](2026-12-31-talk-recording.md)

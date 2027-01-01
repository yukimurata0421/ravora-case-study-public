# ADR-038 · Check sources and spending again before a request leaves

**Reference lookup** · December 29, 2026 (JST)

## Context

Finding a likely article early saves work, but both the question and the
permission to use that article can change before the request leaves.

## Decision

Select a small set of candidates first. Recheck the question, source access
and freshness at dispatch. Reserve the cost under the spending lock. Omit
unavailable evidence and keep unresolved reservations charged until
settlement.

## Evidence and limits

The checks use local source and budget fixtures. A matching article title
alone cannot verify the requested fact.

## Related material

[Article lookup](../../src/ravora/article_lookup.py) · [Usage](../../src/ravora/storage/usage.py) · [Spending tests](../../tests/test_spend_guard.py)

---

[Previous · ADR-037](2026-12-29-ray-next.md) | [All decisions](README.md) | [Next · ADR-039](2026-12-30-interrupted-reply.md)

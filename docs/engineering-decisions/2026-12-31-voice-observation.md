# ADR-045 · Observe private conversations independently of broadcast state

**Development monitoring** · December 31, 2026 (JST)

## Context

A public channel can be offline while a private conversation is running. A
stale observation can also outlive the session that produced it.

## Decision

Collect local timing and database facts. Have a separate observer check their
sequence, session and freshness. Treat missing evidence as unknown. Keep
capture, recognition, storage and playback observations separate from recovery
decisions.

## Evidence and limits

The public package includes the local measurement code. The private receiver,
its configuration and live records stay outside the package.

## Related material

[Voice timing](../../src/ravora/voice_trace.py) · [Database timing](../../src/ravora/voice_db_trace.py)

---

[Previous · ADR-044](2026-12-31-development-root.md) | [All decisions](README.md) | [Next · ADR-046](2026-12-31-first-response.md)

# ADR-040 · Identify devices and check whether transmission is advancing

**Device assignment and a December 31 follow-up** · December 30–31, 2026 (JST)

## Context

A device number can change across processes. A single transport observation
can also show a temporary gap between bytes sent and bytes acknowledged.

## Decision

Identify devices by stable identifiers. When acknowledgements lag, allow a
bounded 1.6 seconds for a fresh sample on the same connection. Rereading the
same observation cannot extend that window. Stop the affected conversation if
the connection changes.

## Evidence and limits

The device fixtures and transport replay use synthetic observations. They
exercise the decision logic without assigning real hardware or restarting a
stream.

## Related material

[Device fixtures](../../tests/test_gpu_devices.py) · [Transport replay](../history/2026-12-31-voice-recording.md#when-to-stop)

---

[Previous · ADR-039](2026-12-30-interrupted-reply.md) | [All decisions](README.md) | [Next · ADR-041](2026-12-31-nano-b3.md)

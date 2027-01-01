# ADR-044 · Separate the editing tree from experiments and shared data

**Development layout** · December 31, 2026 (JST)

## Context

Several experiments needed a common starting point. Reusing their working
copies for current edits made it difficult to reproduce earlier measurements.

## Decision

Use one development tree for current changes. Keep experimental copies,
results and shared data separately. Preserve the locations and identities
referenced by earlier measurements. Select public files individually and
record their digests.

## Evidence and limits

The portable validator checks the selected files against their public hashes.
It works without access to the development workspace and cannot verify a
running deployment.

## Related material

[Public contents](../../publication/README.md) · [Validator](../../scripts/validate_public.py)

---

[Previous · ADR-043](2026-12-31-talk-recording.md) | [All decisions](README.md) | [Next · ADR-045](2026-12-31-voice-observation.md)

# Ray architecture decisions

These eleven records cover the December 29–31, 2026 changes to voice,
playback and storage. Dates use Japan Standard Time (JST). The numbering
follows the development history.

[Module guide](../architecture/ray-next.md) · [January update](../history/2027-01-01-ray-modules.md) · [Choosing a venue for live conversation](2026-11-24-interactive-live-platform.md)

## From draft speech to confirmed playback

| Record | Date (2026) | Decision |
| --- | --- | --- |
| ADR-036 | December 29–30 | [Prepare a reply before granting permission to play it](2026-12-29-owner-voice.md) |
| ADR-037 | December 29 | [Keep the same playback rules while splitting the application](2026-12-29-ray-next.md) |
| ADR-038 | December 29 | [Check sources and spending again before a request leaves](2026-12-29-owner-reference.md) |
| ADR-039 | December 30 | [Remember only the completed parts of an interrupted reply](2026-12-30-interrupted-reply.md) |
| ADR-040 | December 30–31 | [Identify devices and check whether transmission is advancing](2026-12-30-gpu-stream-guard.md) |
| ADR-041 | December 31 | [Choose recognition cadence and turn completion independently](2026-12-31-nano-b3.md) |
| ADR-042 | December 31 | [Keep encyclopedia revisions separate from personal memory](2026-12-31-wiki-isolation.md) |
| ADR-043 | December 31 | [Make a conversation clip an explicit choice](2026-12-31-talk-recording.md) |
| ADR-044 | December 31 | [Separate the editing tree from experiments and shared data](2026-12-31-development-root.md) |
| ADR-045 | December 31 | [Observe private conversations independently of broadcast state](2026-12-31-voice-observation.md) |
| ADR-046 | December 31 | [Prepare connections and spending estimates before the first reply](2026-12-31-first-response.md) |

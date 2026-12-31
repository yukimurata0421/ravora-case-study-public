"""Session and generation fencing for case-study callbacks."""
import datetime as dt
import math
import time
import uuid

class TurnFence:
    """Reject stale callbacks, including callbacks from another process lifetime."""
    def __init__(self):
        self.session = str(uuid.uuid4())
        self.generation = 0
        self.active = None
        self.played = set()

    def begin(self, turn_id: str) -> dict:
        self.generation += 1
        self.active = turn_id
        return dict(session=self.session, generation=self.generation, turn_id=turn_id)

    def current(self, token: dict) -> bool:
        return token == dict(session=self.session, generation=self.generation, turn_id=self.active)

    def claim_playout(self, token: dict) -> bool:
        key = (token.get("session"), token.get("generation"), token.get("turn_id"))
        if not self.current(token) or key in self.played:
            return False
        self.played.add(key)
        return True

    def cancel(self):
        self.generation += 1
        self.active = None


def age(timestamp: str, now: float | None = None) -> float:
    if not isinstance(timestamp, str):
        raise ValueError("TIMESTAMP_MISSING")
    parsed = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("TIMESTAMP_WITHOUT_TIMEZONE")
    return (time.time() if now is None else now) - parsed.timestamp()


def assess_stream(snapshot: dict, baseline: dict | None = None, max_age: float = 12) -> list[str]:
    reasons = []
    for name in ("transport", "runtime"):
        try:
            seconds = age(snapshot[name]["observed_at"])
            if not math.isfinite(seconds) or not -2 <= seconds <= max_age:
                reasons.append(name.upper() + "_STALE_OR_FUTURE")
        except (KeyError, ValueError, TypeError):
            reasons.append(name.upper() + "_OBSERVATION_UNKNOWN")
    t, r = snapshot["transport"], snapshot["runtime"]
    if t.get("state") != "ACK_ADVANCING" or t.get("fifo_recovering") is not False:
        reasons.append("TRANSPORT_NOT_ADVANCING")
    if (r.get("ffmpeg_running") is not True or r.get("runtime_container_ready") is not True
            or r.get("stream_established") is not True or r.get("runtime_snapshot_status") != "VALID"
            or str(r.get("managed_child_cardinality")) != "1"):
        reasons.append("RUNTIME_NOT_CONFIRMED")
    if baseline:
        for name, keys in (("transport", ("ffmpeg_generation", "connection_generation")),
                           ("runtime", ("pod_uid", "ffmpeg_generation"))):
            for key in keys:
                if snapshot[name].get(key) != baseline[name].get(key):
                    reasons.append(key.upper() + "_CHANGED")
        for key in ("fifo_queue_overflows_total", "fifo_recovery_failures_total", "fifo_recovery_reports_total"):
            current, original = t.get(key), baseline["transport"].get(key)
            if not isinstance(current, int) or not isinstance(original, int) or current != original:
                reasons.append(key.upper() + "_CHANGED_OR_UNKNOWN")
        if t.get("ack_bytes_observed_total", -1) < baseline["transport"].get("ack_bytes_observed_total", 0):
            reasons.append("ACK_COUNTER_RESET")
    return reasons

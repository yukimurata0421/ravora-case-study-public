"""Map a JEV reaction to one of Ray's eight poses and continuous face controls."""


def map_jev_to_avatar(
    jev: dict,
    *,
    is_viewer_reply: bool = False,
    topic_hint: str = "",
    phrase_index: int = 0,
) -> dict:
    """Select a preset, intensity and head pose from three scores in [0, 1]."""
    scores = jev.get("scores") or {}
    joy = float(scores.get("joy", 0.20))
    surprise = float(scores.get("surprise", 0.20))
    concern = float(scores.get("concern", 0.20))
    if not all(0 <= score <= 1 for score in (joy, surprise, concern)):
        raise ValueError("JEV scores must be finite and in [0, 1]")
    raw_react = str(jev.get("reaction") or "neutral")
    continuity = list(jev.get("continuity_reactions") or [])

    if (joy >= 0.72 and concern < 0.35) or (raw_react == "joy" and joy >= 0.68):
        preset = "smile"
        intensity = min(1.0, 0.55 + (joy - 0.55) * 1.15)
        yaw, pitch, roll, lx, ly = (0.16, 0.12, -0.22, 0.04, 0.04)
    elif topic_hint == "shy" or (joy >= 0.56 and surprise >= 0.42 and concern < 0.28 and joy < 0.72):
        preset = "shy"
        intensity = min(0.95, 0.50 + joy * 0.55)
        yaw, pitch, roll, lx, ly = (0.34, -0.20, 0.24, -0.18, -0.06)
    elif is_viewer_reply and surprise >= 0.44 and concern < 0.52 and abs(surprise - concern) <= 0.12:
        preset = "tease"
        intensity = min(0.95, 0.65 + surprise * 0.55)
        yaw, pitch, roll, lx, ly = (-0.36, -0.08, -0.26, 0.36, 0.00)
    elif topic_hint == "allure" or (0.42 <= joy < 0.58 and 0.38 <= surprise < 0.62 and concern < 0.32):
        preset = "allure"
        intensity = min(0.90, 0.55 + (joy + surprise) * 0.32)
        yaw, pitch, roll, lx, ly = (-0.24, -0.14, -0.20, 0.15, -0.02)
    elif (surprise >= 0.58 and surprise >= concern + 0.08 and surprise >= joy) or raw_react == "surprise":
        preset = "surprise"
        intensity = min(0.95, 0.50 + (surprise - 0.40) * 1.15)
        yaw, pitch, roll, lx, ly = (-0.16, 0.20, -0.12, 0.04, 0.06)
    elif (concern >= 0.50 and concern >= joy + 0.12) or raw_react in ("concern", "concerned"):
        preset = "troubled"
        intensity = min(0.95, 0.45 + (concern - 0.42) * 1.35)
        yaw, pitch, roll, lx, ly = (0.24, -0.18, 0.18, -0.10, -0.06)
    elif joy >= 0.40 and joy >= concern:
        preset = "soft_smile"
        intensity = min(0.95, 0.45 + joy * 0.72)
        yaw, pitch, roll, lx, ly = (0.18, 0.08, -0.15, 0.06, 0.02)
    else:
        preset = "neutral"
        intensity = 0.90
        yaw, pitch, roll, lx, ly = (0.10, 0.02, -0.06, 0.00, 0.00)

    # Alternate the head tilt between phrases.
    if phrase_index % 2 == 1 and preset in ("neutral", "soft_smile", "smile"):
        yaw = -yaw
        roll = -roll * 0.75
        lx = -lx

    return {
        "preset": preset,
        "intensity": round(intensity, 3),
        "yaw": round(yaw, 3),
        "pitch": round(pitch, 3),
        "roll": round(roll, 3),
        "look_x": round(lx, 3),
        "look_y": round(ly, 3),
        "jev": {
            "reaction": raw_react,
            "scores": {"joy": round(joy, 2), "surprise": round(surprise, 2), "concern": round(concern, 2)},
            "continuity_reactions": continuity,
            "source": str(jev.get("source") or "jev-1.14.0"),
        },
    }


# Synthetic score vectors. The last one also exercises the viewer-reply branch.
EXAMPLES = (
    (0.28, 0.26, 0.30), (0.54, 0.28, 0.16), (0.84, 0.42, 0.10),
    (0.64, 0.48, 0.18), (0.50, 0.46, 0.20), (0.36, 0.78, 0.24),
    (0.16, 0.38, 0.72), (0.21, 0.47, 0.46),
)


def example_pose(index):
    i = index % len(EXAMPLES)
    scores = dict(zip(("joy", "surprise", "concern"), EXAMPLES[i], strict=True))
    return map_jev_to_avatar({"scores": scores, "source": "synthetic"},
                             is_viewer_reply=i == 7, phrase_index=index)


if __name__ == "__main__":
    import json
    print(json.dumps([example_pose(i) for i in range(len(EXAMPLES))], indent=2))

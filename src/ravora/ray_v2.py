"""Ray v2. Only the pose and mouth controls cross the local browser connection."""

from pathlib import Path
import math
import re
from bisect import bisect_right

import numpy as np

from ravora.rendering.bundle import load_bundle


def _accepts(names):
    required = {'ray-v2.js', 'assets/parts_meta.json'}
    return (
        len(names) == 29
        and required <= names
        and all(re.fullmatch(r'assets/parts/[a-zA-Z0-9_]+\.png', n) for n in names - required)
    )


def bind(server, root, section):
    page = b'<!doctype html><meta charset="utf-8"><script type="module" src="/ray-v2.js"></script>'
    bundle = load_bundle(Path(__file__).resolve().parent, 'web/live/ray-v2', section, page, accepts=_accepts, limit=5_000_000)
    server.program_model = bundle.assets
    server.avatar_manifest = dict(type='ray-v2', name='Ray v2', sha256=bundle.digest)


# Continuous JEV mapping and head poses from ray_avatar_v2/scripts/jev_lipsync_bridge.py.
POSES = {
    'smile': (0.16, 0.12, -0.22, 0.04, 0.04),
    'shy': (0.34, -0.20, 0.24, -0.18, -0.06),
    'tease': (-0.36, -0.08, -0.26, 0.36, 0.0),
    'allure': (-0.24, -0.14, -0.20, 0.15, -0.02),
    'surprise': (-0.16, 0.20, -0.12, 0.04, 0.06),
    'troubled': (0.24, -0.18, 0.18, -0.10, -0.06),
    'soft_smile': (0.18, 0.08, -0.15, 0.06, 0.02),
    'neutral': (0.10, 0.02, -0.06, 0.0, 0.0),
}


def pose(expression, motion, scores=None, viewer=False, phrase=0, *, emotion=None):
    def score(key):
        value = scores.get(key) if isinstance(scores, dict) else None
        return value if isinstance(value, (float, int)) and 0 <= value <= 1 else 0.2

    joy, surprise, concern = map(score, ('joy', 'surprise', 'concern'))
    if emotion is not None:
        preset, intensity = emotion.preset, emotion.intensity
        expression = emotion.feeling
    elif expression in ('concerned', 'concern') or concern >= 0.57:
        preset, intensity = 'troubled', max(0.55, min(0.95, concern))
    elif joy >= 0.72 and concern < 0.35 or expression == 'joy' and joy >= 0.68:
        preset, intensity = 'smile', min(1.0, 0.55 + (joy - 0.55) * 1.15)
    elif 0.56 <= joy < 0.72 and surprise >= 0.42 and concern < 0.28:
        preset, intensity = 'shy', min(0.95, 0.50 + joy * 0.55)
    elif viewer and score('playful') >= 0.70 and concern < 0.40:
        preset, intensity = 'tease', min(0.95, score('playful'))
    elif 0.42 <= joy < 0.58 and 0.38 <= surprise < 0.62 and concern < 0.32:
        preset, intensity = 'allure', min(0.90, 0.55 + (joy + surprise) * 0.32)
    elif surprise >= max(0.58, concern + 0.08, joy) or expression == 'surprise':
        preset, intensity = 'surprise', min(0.95, 0.50 + (max(0.58, surprise) - 0.40) * 1.15)
    elif concern >= max(0.50, joy + 0.12) or expression in ('concerned', 'concern'):
        preset, intensity = 'troubled', min(0.95, 0.45 + (max(0.5, concern) - 0.42) * 1.35)
    elif joy >= max(0.40, concern) or expression == 'joy':
        preset, intensity = 'soft_smile', min(0.95, 0.45 + max(0.4, joy) * 0.72)
    else:
        preset, intensity = 'neutral', 0.90
    yaw, pitch, roll, lx, ly = POSES[preset]
    if phrase % 2 and preset in ('neutral', 'soft_smile', 'smile'):
        yaw, roll, lx = -yaw, -roll * 0.75, -lx
    if expression == 'thinking' or motion == 'look_away':
        lx, ly = 0.38, 0.22
    if motion == 'nod':
        pitch -= 0.15
    face = dict(
        preset=preset,
        intensity=round(intensity, 3),
        yaw=yaw,
        pitch=pitch,
        roll=roll,
        look_x=lx,
        look_y=ly,
        phrase=phrase,
    )
    # Apply nuanced rig parameters for extended feelings and provisional listening cues.
    if expression == 'angry':
        face.update(
            yaw=-0.05,
            pitch=-0.08,
            roll=-0.04,
            look_x=0.0,
            look_y=0.04,
            eye_open=0.72,
            eye_smile=0.0,
            brow_y=-0.45,
            brow_angle=0.85,
            mouth_form=-0.62,
            blush=0.16,
            transition_ms=340,
        )
    elif expression == 'irritated':
        face.update(
            yaw=0.20,
            pitch=-0.06,
            roll=0.10,
            look_x=0.34,
            look_y=0.04,
            eye_open=0.82,
            eye_smile=0.0,
            brow_y=-0.26,
            brow_angle=0.52,
            mouth_form=-0.36,
            blush=0.08,
            transition_ms=380,
        )
    elif expression == 'quiet_anger':
        face.update(
            yaw=0.0,
            pitch=-0.06,
            roll=0.0,
            look_x=0.0,
            look_y=0.0,
            eye_open=0.78,
            eye_smile=0.0,
            brow_y=-0.34,
            brow_angle=0.38,
            mouth_form=-0.42,
            blush=0.0,
            transition_ms=600,
        )
    elif expression == 'disappointed':
        face.update(
            yaw=0.12,
            pitch=-0.32,
            roll=0.14,
            look_x=0.06,
            look_y=-0.40,
            eye_open=0.74,
            eye_smile=0.0,
            brow_y=-0.26,
            brow_angle=-0.46,
            mouth_form=-0.50,
            blush=0.04,
            transition_ms=560,
        )
    elif expression == 'disbelief':
        face.update(
            yaw=0.26,
            pitch=-0.16,
            roll=0.22,
            look_x=0.42,
            look_y=0.10,
            eye_open=0.64,
            eye_smile=0.0,
            brow_y=-0.16,
            brow_angle=-0.12,
            mouth_form=-0.24,
            blush=0.0,
            transition_ms=440,
        )
    elif expression == 'listening_attentive':
        face.update(
            preset='neutral',
            intensity=0.65,
            yaw=0.0,
            pitch=-0.05,
            roll=0.02,
            look_x=0.0,
            look_y=0.0,
            brow_y=0.09,
            transition_ms=200,
        )
    elif expression == 'listening_surprise':
        face.update(
            preset='surprise',
            intensity=0.62,
            yaw=-0.06,
            pitch=0.18,
            roll=-0.08,
            look_x=0.0,
            look_y=0.06,
            eye_open=1.10,
            brow_y=0.62,
            transition_ms=220,
        )
    elif expression == 'listening_tilt':
        face.update(
            preset='neutral',
            intensity=0.75,
            yaw=0.10,
            pitch=-0.04,
            roll=0.24,
            look_x=0.06,
            look_y=0.04,
            brow_y=0.14,
            transition_ms=520,
        )
    elif expression == 'listening_warm':
        face.update(
            preset='soft_smile',
            intensity=0.52,
            yaw=0.08,
            pitch=0.04,
            roll=-0.12,
            look_x=0.0,
            look_y=0.02,
            eye_smile=0.34,
            mouth_form=0.48,
            transition_ms=640,
        )
    elif expression == 'listening_serious':
        face.update(
            preset='neutral',
            intensity=0.85,
            yaw=0.0,
            pitch=-0.06,
            roll=0.0,
            look_x=0.0,
            look_y=0.0,
            eye_smile=0.0,
            brow_y=-0.16,
            brow_angle=-0.24,
            mouth_form=-0.12,
            transition_ms=620,
        )
    elif expression == 'listening_confused':
        face.update(
            preset='troubled',
            intensity=0.46,
            yaw=0.14,
            pitch=-0.08,
            roll=0.20,
            look_x=0.12,
            look_y=0.02,
            eye_open=0.90,
            eye_smile=0.0,
            brow_y=-0.12,
            brow_angle=-0.42,
            mouth_form=-0.18,
            transition_ms=480,
        )
    return face


VOWELS = {
    'A': (0.24, 0.0, 1.04),
    'E': (0.4, 0.0, 0.88),
    'I': (0.54, 0.0, 0.62),
    'O': (-0.56, 0.85, 0.92),
    'U': (-0.4, 0.62, 0.62),
    'closed': (0.10, 0.0, 0.18),
}


def _inner_cues(face, emotion):
    """共演の本音を演技姿勢に小さく重ねる。口形、演技の種類、姿勢には触れない。"""
    strength = min(1.0, max(0.0, emotion.intensity))
    gaze, brow, blush = {
        'smile': (0.055, 0.05, 0.13),
        'tease': (0.09, 0.07, 0.10),
        'proud': (0.07, 0.08, 0.08),
        'shy': (-0.19, -0.09, 0.32),
        'curious': (0.12, 0.09, 0.0),
        'surprise': (0.0, 0.14, 0.0),
        'empathy': (0.0, -0.15, 0.0),
        'disappointed': (-0.06, -0.12, 0.0),
        'angry': (0.0, 0.16, 0.09),
        'irritated': (0.12, 0.10, 0.05),
    }.get(emotion.feeling, (0.0, 0.0, 0.0))
    for key, delta in (('look_x', gaze), ('brow_angle', brow), ('blush', blush)):
        if delta:
            face[key] = max(-1.0, min(1.0, face.get(key, 0.0) + strength * delta))


def controls(stage, clip, *, lead_frames=0):
    """Snapshot dry audio on the program clock before the browser worker can fall behind."""
    from ravora.live_media import RATE, SAMPLES

    emotion = getattr(stage, 'emotion', None)
    performing = stage.speaker == 'Ray' and getattr(stage, 'acting', 'normal') != 'normal'
    layered = performing and getattr(emotion, 'integrated', False)
    if layered:
        # 先に演技の基準姿勢を決め、本音の強い表情パラメータを持ち込まない。
        face = pose('neutral', stage.motion, phrase=getattr(clip, 'phrase', 0))
    else:
        face = pose(
            stage.expression,
            stage.motion,
            getattr(clip, 'jev_scores', None),
            getattr(clip, 'viewer', False),
            getattr(clip, 'phrase', 0),
            emotion=emotion,
        )
    if performing:
        from ravora.ray_acting import pose as act

        act(face, stage.acting, bool(stage.pan))
        if layered:
            _inner_cues(face, emotion)
    topic = getattr(stage, 'display_topic', None)
    if getattr(stage, 'bookend', '') or getattr(topic, 'section', '') == 'question':
        face.update(look_x=0.0, look_y=0.0, yaw=face['yaw'] * 0.5)
    if getattr(stage, 'chat_glance', False):
        face.update(look_x=0.72, look_y=0.12)
    if clip is None or stage.speaker != 'Ray':
        return face, 0.0, 0.15, 0.0
    # The asynchronous canvas becomes visible on the next program tick.
    # Only read ahead within this claimed clip, never into the next utterance.
    start = clip.frame_start + lead_frames * 2 * SAMPLES
    stop = min(start + 2 * SAMPLES, len(clip.pcm), len(clip.playout_pcm))
    if start >= stop:
        return face, 0.0, 0.15, 0.0
    at = (start + stop) / (4 * RATE)
    index = bisect_right(clip.plan_times, at) - 1
    vowel = clip.plan[index]['shape'] if index >= 0 and at < clip.plan[index]['end'] else ''
    form, rounded, gain = VOWELS.get(vowel, (0.16, 0.0, 0.72))
    dry = np.frombuffer(clip.pcm[start:stop], dtype='<i2').astype(np.float32)
    rms = math.sqrt(float(np.mean(dry * dry))) / 32768 if dry.size else 0.0
    amount = min(1.0, max(0.0, (rms - 0.010) / max(0.03, getattr(clip, 'voice_rms', 0.12) - 0.010))) ** 0.72
    return face, min(0.92, amount * gain), form, rounded if amount else 0.0

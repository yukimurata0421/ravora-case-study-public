"""Ray v2. Only the pose and mouth controls cross the local browser connection."""
from bisect import bisect_right
from hashlib import sha256
import json
import math
import re

import numpy as np

from ravora.live_media import RATE, SAMPLES
from ravora.settings import SettingsError


def bind(server, root, section):
    from pathlib import Path
    directory = (Path(__file__).resolve().parent/'web/live/ray-v2').resolve(strict=True)
    manifest = (directory/'manifest.json').read_bytes()
    digest = sha256(manifest).hexdigest()
    if digest != section.get('bundle_sha256'):
        raise SettingsError('PROGRAM_AVATAR_ASSET_CHANGED')
    files = json.loads(manifest)
    types = {'ray-v2.js':'application/javascript', 'assets/parts_meta.json':'application/octet-stream'}
    if len(files) != 29 or not types.keys() <= files.keys():
        raise SettingsError('INVALID_PROGRAM_AVATAR_ASSET')
    assets = {'/program-avatar': (
        b'<!doctype html><meta charset="utf-8"><script type="module" src="/ray-v2.js"></script>',
        'text/html; charset=utf-8')}
    for name, expected in files.items():
        if name not in types and not re.fullmatch(r'assets/parts/[a-zA-Z0-9_]+\.png',name):
            raise SettingsError('INVALID_PROGRAM_AVATAR_ASSET')
        path = (directory/name).resolve(strict=True)
        if not path.is_relative_to(directory) or path.stat().st_size > 5_000_000:
            raise SettingsError('INVALID_PROGRAM_AVATAR_ASSET')
        data = path.read_bytes()
        if sha256(data).hexdigest() != expected:
            raise SettingsError('PROGRAM_AVATAR_ASSET_CHANGED')
        assets['/'+name] = data, types.get(name,'image/png')
    server.program_model = assets
    server.avatar_manifest = dict(type='ray-v2', name='Ray v2', sha256=digest)


# Continuous JEV mapping and head poses from ray_avatar_v2/scripts/jev_lipsync_bridge.py.
POSES = {
    'smile': (.16,.12,-.22,.04,.04), 'shy': (.34,-.20,.24,-.18,-.06),
    'tease': (-.36,-.08,-.26,.36,0.), 'allure': (-.24,-.14,-.20,.15,-.02),
    'surprise': (-.16,.20,-.12,.04,.06), 'troubled': (.24,-.18,.18,-.10,-.06),
    'soft_smile': (.18,.08,-.15,.06,.02), 'neutral': (.10,.02,-.06,0.,0.),
}


def pose(expression, motion, scores=None, viewer=False, phrase=0, *, emotion=None):
    def score(key):
        value = scores.get(key) if isinstance(scores,dict) else None
        return value if isinstance(value,(float,int)) and 0 <= value <= 1 else .2
    joy, surprise, concern = map(score,('joy','surprise','concern'))
    if emotion is not None:
        preset, intensity = emotion.preset, emotion.intensity
        expression = emotion.feeling
    elif expression in ('concerned', 'concern') or concern >= .57:
        preset, intensity = 'troubled', max(.55, min(.95, concern))
    elif joy >= .72 and concern < .35 or expression == 'joy' and joy >= .68:
        preset, intensity = 'smile', min(1.,.55+(joy-.55)*1.15)
    elif .56 <= joy < .72 and surprise >= .42 and concern < .28:
        preset, intensity = 'shy', min(.95,.50+joy*.55)
    elif viewer and score('playful') >= .70 and concern < .40:
        preset, intensity = 'tease', min(.95,score('playful'))
    elif .42 <= joy < .58 and .38 <= surprise < .62 and concern < .32:
        preset, intensity = 'allure', min(.90,.55+(joy+surprise)*.32)
    elif surprise >= max(.58,concern+.08,joy) or expression == 'surprise':
        preset, intensity = 'surprise', min(.95,.50+(max(.58,surprise)-.40)*1.15)
    elif concern >= max(.50,joy+.12) or expression in ('concerned','concern'):
        preset, intensity = 'troubled', min(.95,.45+(max(.5,concern)-.42)*1.35)
    elif joy >= max(.40,concern) or expression == 'joy':
        preset, intensity = 'soft_smile', min(.95,.45+max(.4,joy)*.72)
    else:
        preset, intensity = 'neutral', .90
    yaw,pitch,roll,lx,ly = POSES[preset]
    if phrase % 2 and preset in ('neutral','soft_smile','smile'):
        yaw,roll,lx = -yaw,-roll*.75,-lx
    if expression == 'thinking' or motion == 'look_away':
        lx,ly = .38,.22
    if motion == 'nod':
        pitch -= .15
    face = dict(preset=preset,intensity=round(intensity,3),yaw=yaw,pitch=pitch,roll=roll,
                look_x=lx,look_y=ly,phrase=phrase)
    # Apply nuanced rig parameters for extended feelings and provisional listening cues.
    if expression == 'angry':
        face.update(yaw=-.05, pitch=-.08, roll=-.04, look_x=0., look_y=.04,
                    eye_open=.72, eye_smile=0., brow_y=-.45, brow_angle=.85, mouth_form=-.62, blush=.16, transition_ms=340)
    elif expression == 'irritated':
        face.update(yaw=.20, pitch=-.06, roll=.10, look_x=.34, look_y=.04,
                    eye_open=.82, eye_smile=0., brow_y=-.26, brow_angle=.52, mouth_form=-.36, blush=.08, transition_ms=380)
    elif expression == 'quiet_anger':
        face.update(yaw=0., pitch=-.06, roll=0., look_x=0., look_y=0.,
                    eye_open=.78, eye_smile=0., brow_y=-.34, brow_angle=.38, mouth_form=-.42, blush=0., transition_ms=600)
    elif expression == 'disappointed':
        face.update(yaw=.12, pitch=-.32, roll=.14, look_x=.06, look_y=-.40,
                    eye_open=.74, eye_smile=0., brow_y=-.26, brow_angle=-.46, mouth_form=-.50, blush=.04, transition_ms=560)
    elif expression == 'disbelief':
        face.update(yaw=.26, pitch=-.16, roll=.22, look_x=.42, look_y=.10,
                    eye_open=.64, eye_smile=0., brow_y=-.16, brow_angle=-.12, mouth_form=-.24, blush=0., transition_ms=440)
    elif expression == 'listening_attentive':
        face.update(preset='neutral', intensity=.65, yaw=0., pitch=-.05, roll=.02,
                    look_x=0., look_y=0., brow_y=.09, transition_ms=200)
    elif expression == 'listening_surprise':
        face.update(preset='surprise', intensity=.62, yaw=-.06, pitch=.18, roll=-.08,
                    look_x=0., look_y=.06, eye_open=1.10, brow_y=.62, transition_ms=220)
    elif expression == 'listening_tilt':
        face.update(preset='neutral', intensity=.75, yaw=.10, pitch=-.04, roll=.24,
                    look_x=.06, look_y=.04, brow_y=.14, transition_ms=520)
    elif expression == 'listening_warm':
        face.update(preset='soft_smile', intensity=.52, yaw=.08, pitch=.04, roll=-.12,
                    look_x=0., look_y=.02, eye_smile=.34, mouth_form=.48, transition_ms=640)
    elif expression == 'listening_serious':
        face.update(preset='neutral', intensity=.85, yaw=0., pitch=-.06, roll=0.,
                    look_x=0., look_y=0., eye_smile=0., brow_y=-.16, brow_angle=-.24, mouth_form=-.12, transition_ms=620)
    elif expression == 'listening_confused':
        face.update(preset='troubled', intensity=.46, yaw=.14, pitch=-.08, roll=.20,
                    look_x=.12, look_y=.02, eye_open=.90, eye_smile=0., brow_y=-.12, brow_angle=-.42, mouth_form=-.18, transition_ms=480)
    return face


VOWELS = {'A':(.24,0.,1.04), 'E':(.4,0.,.88), 'I':(.54,0.,.62),
          'O':(-.56,.85,.92), 'U':(-.4,.62,.62), 'closed':(.10,0.,.18)}


def _inner_cues(face, emotion):
    """共演の本音を演技姿勢に小さく重ねる。口形、演技の種類、姿勢には触れない。"""
    strength = min(1., max(0., emotion.intensity))
    gaze, brow, blush = {
        'smile': (.055, .05, .13), 'tease': (.09, .07, .10), 'proud': (.07, .08, .08),
        'shy': (-.19, -.09, .32), 'curious': (.12, .09, 0.), 'surprise': (0., .14, 0.),
        'empathy': (0., -.15, 0.), 'disappointed': (-.06, -.12, 0.),
        'angry': (0., .16, .09), 'irritated': (.12, .10, .05),
    }.get(emotion.feeling, (0., 0., 0.))
    for key, delta in (('look_x', gaze), ('brow_angle', brow), ('blush', blush)):
        if delta:
            face[key] = max(-1., min(1., face.get(key, 0.) + strength*delta))


def controls(stage, clip, *, lead_frames=0):
    """Snapshot dry audio on the program clock before the browser worker can fall behind."""
    emotion = getattr(stage,'emotion',None)
    performing = stage.speaker == 'Ray' and getattr(stage, 'acting', 'normal') != 'normal'
    layered = performing and getattr(emotion, 'integrated', False)
    if layered:
        # 先に演技の基準姿勢を決め、本音の強い表情パラメータを持ち込まない。
        face = pose('neutral', stage.motion, phrase=getattr(clip,'phrase',0))
    else:
        face = pose(stage.expression,stage.motion,getattr(clip,'jev_scores',None),
                    getattr(clip,'viewer',False),getattr(clip,'phrase',0),emotion=emotion)
    if performing:
        from ravora.ray_acting import pose as act
        act(face, stage.acting, bool(stage.pan))
        if layered:
            _inner_cues(face, emotion)
    topic = getattr(stage, 'display_topic', None)
    if getattr(stage, 'bookend', '') or getattr(topic, 'section', '') == 'question':
        face.update(look_x=0., look_y=0., yaw=face['yaw']*.5)
    if getattr(stage, 'chat_glance', False):
        face.update(look_x=.72, look_y=.12)
    if clip is None or stage.speaker != 'Ray':
        return face,0.,.15,0.
    # The asynchronous canvas becomes visible on the next program tick.
    # Only read ahead within this claimed clip, never into the next utterance.
    start = clip.frame_start + lead_frames * 2*SAMPLES
    stop = min(start + 2*SAMPLES,len(clip.pcm),len(clip.playout_pcm))
    if start >= stop:
        return face,0.,.15,0.
    at = (start + stop) / (4*RATE)
    index = bisect_right(clip.plan_times,at)-1
    vowel = clip.plan[index]['shape'] if index >= 0 and at < clip.plan[index]['end'] else ''
    form, rounded, gain = VOWELS.get(vowel,(.16,0.,.72))
    dry = np.frombuffer(clip.pcm[start:stop],dtype='<i2').astype(np.float32)
    rms = math.sqrt(float(np.mean(dry*dry)))/32768 if dry.size else 0.
    amount = min(1.,max(0.,(rms-.010)/max(.03,getattr(clip,'voice_rms',.12)-.010)))**.72
    return face,min(.92,amount*gain),form,rounded if amount else 0.

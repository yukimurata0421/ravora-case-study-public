"""花音の1発話に閉じた演技。JEVのスコアや人格の状態は書き換えない。"""
from dataclasses import dataclass

import numpy as np

from ravora.ray_v2_voice import RATE, PITCH_RATIO


@dataclass(frozen=True)
class Style:
    speed: float
    strength: float
    tempo: float
    ratio: tuple
    db: float
    attack: float


STYLES = {
    'normal': Style(1., .95, 1., PITCH_RATIO, 0., .04),
    'weary': Style(.94, .80, .86, (224, 240), -1., .04),
    'proud': Style(1.045, 1.025, 1.04, (281, 288), -.5, .014),
    'serious': Style(.965, .76, .85, PITCH_RATIO, -.5, .04),
    'ironic': Style(.985, 1.08, .93, (272, 288), -.8, .025),
    'sulky': Style(.94, .91, 1.06, (270, 288), -1.4, .06),
    'delighted': Style(1.05, 1.08, 1.07, (283, 288), -.7, .018),
    'surprised': Style(1.035, 1.12, 1.10, (286, 288), -.8, .012),
    'shy': Style(.94, .89, .92, (279, 288), -2., .055),
    'warm': Style(.955, .90, .91, PITCH_RATIO, -1.2, .04),
    'amused': Style(1.025, 1.04, 1.08, (280, 288), -.7, .03),
    'aside': Style(.945, .76, .88, PITCH_RATIO, -3.5, .035),
    # 拡張演技（花音の声質を保ちつつ速度・抑揚・音程・間・明瞭度で差分を作る）
    'irritated': Style(1.055, 1.15, 1.12, (277, 288), .4, .014),
    'angry': Style(1.015, 1.22, 1.16, (274, 288), .8, .012),
    'quiet_anger': Style(.905, .68, .80, (264, 288), -1.4, .032),
    'disappointed': Style(.91, .72, .82, (268, 288), -1.8, .045),
    'worried': Style(.95, .86, .88, (274, 288), -1.0, .04),
}
BEATS = {
    'weary': .42,
    'quiet_anger': .26,
    'disappointed': .20,
    'sulky': .19,
    'shy': .14,
    'amused': .12,
    'angry': .07,
}
_TONE_TO_STYLE = {
    'plain': 'normal', 'happy': 'delighted', 'wow': 'surprised', 'quip': 'ironic',
}


def reply_deadline(started, last_voice=None):
    """声の演技のための追加無音の上限。終話までに待った時間も含む。"""
    limit = started + 1.8
    return min(limit, last_voice + 1.55) if last_voice is not None else limit


def choose(direction, speech=None, face=None, heard=None):
    """声は演技指示と拒否制約だけで選ぶ。旧比較スクリプトの後続引数は無視する。"""
    if direction.blocked or direction.reaction == 'stop':
        return 'serious'
    if direction.reaction == 'resume':
        return 'normal'
    if direction.move == 'straight':
        return direction.tone if direction.tone in ('worried', 'warm', 'disappointed') else 'serious'
    if direction.tone == 'aside' and not direction.aside:
        return 'normal'
    if not direction.tone:
        # 旧経路の明示的な演出指示だけを残す。感情評価から演技を推定しない。
        if direction.move in ('guess','irony'):
            return 'weary'
        if direction.bit:
            return 'proud'
        return 'normal'
    return _TONE_TO_STYLE.get(direction.tone, direction.tone if direction.tone in STYLES else 'normal')


def configure(query, name, pace):
    style = STYLES[name]
    low, high = style.ratio
    # Compensate for the exact stretch used below, keeping pitchScale at zero.
    query.update(speedScale=round(pace * style.speed * high / low, 5),
                 intonationScale=style.strength, tempoDynamicsScale=style.tempo,
                 prePhonemeLength=style.attack)


def finish(samples, plan, name, pause, close):
    audio = samples.astype(np.float32)
    if len(audio) >= 101:
        if close:
            # Zero phase low shelf. No delayed copy in the opposite ear.
            low = np.convolve(audio, np.hanning(101).astype(np.float32) / 50, mode='same')
            audio += .16 * low
        elif name in ('angry', 'irritated'):
            # Subtle high-mid clarity edge without harsh distortion, keeping Kanon timbre intact.
            smooth = np.convolve(audio, np.hanning(21).astype(np.float32) / 10, mode='same')
            audio += (.10 if name == 'angry' else .06) * (audio - smooth)
        elif name in ('quiet_anger', 'disappointed'):
            # Gentle upper-edge softening for calm/subdued delivery.
            smooth = np.convolve(audio, np.hanning(15).astype(np.float32) / 7, mode='same')
            audio = .86 * audio + .14 * smooth
    peak = float(np.max(np.abs(audio), initial=1.))
    audio *= min(10 ** (STYLES[name].db / 20), (27000 if close else 30000) / peak)
    if pause and len(audio) + pause <= 60 * RATE:
        audio = np.pad(audio, (pause, 0))
        plan = [dict(p, start=p['start'] + pause / RATE, end=p['end'] + pause / RATE) for p in plan]
    return np.rint(audio).astype('<i2'), plan


def stereo(mono, ray, pan):
    """Pan only Ray. Keep the host centred and the L/R fold-down sample-identical."""
    centre = np.frombuffer(mono, '<i2').astype(np.int32)
    change = np.rint(np.frombuffer(ray, '<i2') * np.float32(pan)).astype(np.int32)
    room = np.maximum(0, 32767 - np.abs(centre))
    change = np.clip(change, -room, room)
    return np.column_stack((centre-change, centre+change)).astype('<i2').tobytes()


def pose(face, style, close):
    if style == 'proud':
        face.update(preset='tease', intensity=.65, pitch=.14, roll=-.20,
                    yaw=-.15 if close else -.30, look_x=.0 if close else .18, look_y=.02,
                    eye_smile=.26, mouth_form=.78, transition_ms=380)
    elif style == 'irritated':
        # 軽い苛立ち: 眉を寄せる、視線を外す、笑顔なし
        face.update(preset='neutral', intensity=.75, yaw=.22, pitch=-.06, roll=.10,
                    look_x=.38, look_y=.04, eye_open=.82, eye_smile=0.,
                    brow_y=-.28, brow_angle=.55, mouth_form=-.38, blush=.08, transition_ms=340)
    elif style == 'angry':
        # 怒り: 目を細める、相手を正面から見る、はっきり眉を寄せる
        face.update(preset='neutral', intensity=.88, yaw=-.05, pitch=-.08, roll=-.04,
                    look_x=0., look_y=.04, eye_open=.72, eye_smile=0.,
                    brow_y=-.45, brow_angle=.88, mouth_form=-.65, blush=.18, transition_ms=320)
    elif style == 'quiet_anger':
        # 静かな怒り: 笑顔が消える、動作を抑える、低く冷静な視線
        face.update(preset='neutral', intensity=.90, yaw=0., pitch=-.06, roll=0.,
                    look_x=0., look_y=0., eye_open=.78, eye_smile=0.,
                    brow_y=-.36, brow_angle=.40, mouth_form=-.45, blush=0., transition_ms=560)
    elif style == 'disappointed':
        # 落胆: 視線を落とす、姿勢を下げる
        face.update(preset='troubled', intensity=.65, yaw=.12, pitch=-.34, roll=.14,
                    look_x=.06, look_y=-.44, eye_open=.74, eye_smile=0.,
                    brow_y=-.28, brow_angle=-.48, mouth_form=-.52, blush=.04, transition_ms=520)
    elif style == 'weary':
        # 呆れ: 半目、首を傾ける
        face.update(preset='neutral', intensity=.78, yaw=.28, pitch=-.18, roll=.22,
                    look_x=.44, look_y=.12, eye_open=.62, eye_smile=0.,
                    brow_y=-.18, brow_angle=-.15, mouth_form=-.25, blush=0., transition_ms=440)
    elif style == 'ironic':
        face.update(preset='tease', intensity=.48, yaw=-.21, pitch=.08, roll=.26,
                    look_x=.21, look_y=.04, eye_open=.78, brow_angle=.25, transition_ms=400)
    elif style == 'sulky':
        # 拗ねる: 横を向く、口元を不満げにする
        face.update(preset='troubled', intensity=.48, yaw=.45, pitch=-.14, roll=.14,
                    look_x=.55, look_y=.06, eye_open=.84, eye_smile=0.,
                    brow_y=-.16, brow_angle=.22, mouth_form=-.58, blush=.32, transition_ms=420)
    elif style in ('delighted', 'amused'):
        face.update(preset='smile', intensity=.86, yaw=.14, pitch=.17 if style == 'delighted' else -.09,
                    roll=-.24, look_x=.05, look_y=.03, transition_ms=380)
    elif style == 'surprised':
        face.update(preset='surprise', intensity=.89, yaw=-.12, pitch=.24, roll=-.10,
                    look_x=.02, look_y=.07, transition_ms=260)
    elif style == 'shy':
        face.update(preset='shy', intensity=.74, yaw=.29, pitch=-.17, roll=.23,
                    look_x=-.21, look_y=-.08, transition_ms=440)
    elif style == 'aside':
        face.update(preset='soft_smile', intensity=.39, yaw=.10 if close else 0., pitch=-.09,
                    roll=.09, look_x=0., look_y=.02, transition_ms=460)
    elif style == 'warm':
        face.update(preset='soft_smile', intensity=.58, yaw=.08, pitch=-.03, roll=-.09,
                    look_x=0., look_y=.01, transition_ms=480)
    elif style == 'worried':
        # 本気の心配: 困った表情、相手をまっすぐ見る
        face.update(preset='troubled', intensity=.78, yaw=.06, pitch=-.14, roll=.12,
                    look_x=0., look_y=.02, eye_open=.92, eye_smile=0.,
                    brow_y=-.20, brow_angle=-.82, mouth_form=-.50, blush=.06, transition_ms=480)
    elif style == 'serious':
        if face.get('preset') != 'troubled':
            face.update(preset='neutral', intensity=.80)
        face.update(pitch=-.04, yaw=0., roll=0., look_x=0., look_y=.02, eye_smile=0., transition_ms=480)

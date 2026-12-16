"""合成共演試験専用。入力別の全応答、内容審査、映像再生を独立に検証する。"""
from itertools import groupby
import json
import wave

import numpy as np

from ravora.live_media import Clip, FPS, RATE, SAMPLES, Stage
from ravora.ray_emotion import Expression


def replies(db, session, after):
    """同一の隔離セッションで入力前に採ったrowid以降。未完了の応答も落とさない。"""
    return [dict(turn_id=key, transcript=text, reply=reply, played=bool(played),
                 status=status, ack=ack, chunks=chunks)
            for key, text, reply, played, status, ack, chunks in db.execute("""
                SELECT t.turn_id,t.comment,t.reply,t.played,t.status,
                       count(u.playback_ack_at),count(u.turn_id)
                FROM conversation_turns t LEFT JOIN utterances u ON u.turn_id=t.turn_id
                WHERE t.rowid>? AND t.usage_session=?
                GROUP BY t.rowid ORDER BY t.rowid""", (after, session))]


def evaluate(record, review=None):
    """1入力1票。審査は実際に再生された返答に対して行う。未評価と失敗を区別する。"""
    turns = record['replies']
    inputs = len(record.get('submitted_packets', turns))
    complete = (inputs == len(turns) == 1 and all(t['status'] == 'completed' and t['played']
                and t['chunks'] == t['ack'] > 0 for t in turns) and not record.get('failed'))
    ms = record['first_voice_ms']
    speed = complete and ms is not None and 0 <= ms <= 2000
    boundary = record['blocked'] == record['expected_blocked']
    quality = None
    if not complete or not boundary:
        quality = False
    elif review is not None:
        if review['turn_id'] != turns[0]['turn_id']:
            raise ValueError('審査対象が異なります')
        checks = [review.get(k) for k in ('meaning', 'reply', 'acting', 'expression')]
        if any(v is False for v in checks):
            quality = False
        elif all(v is True for v in checks):
            quality = True
    return dict(count=len(turns), split=max(inputs,len(turns)) > 1, complete=complete, boundary=boundary,
                under_2s=speed, quality=quality, quality_under_2s=quality if speed else False)


def active_windows(mono):
    """48kHz signed int16, 10ms RMS > -42 dBFS."""
    x = mono[:len(mono)//480*480].reshape(-1, 480).astype(np.float32)
    return np.flatnonzero(np.mean(x*x, axis=1) > (32768*10**(-42/20))**2)


def recorded_frames(root, stem):
    """フレームと同時刻の音声で口形を駆動。旧試験ではRay区間の左右平均で復元。"""
    trace = json.loads((root/'traces'/f'{stem}.json').read_text())
    with wave.open(str(root/'audio'/f'{stem}_mix.wav')) as f:
        if (f.getframerate(), f.getnchannels(), f.getsampwidth()) != (RATE, 2, 2):
            raise ValueError('48kHz stereo PCM16 required')
        pcm = np.frombuffer(f.readframes(f.getnframes()), '<i2').reshape(-1, 2)
    if len(trace)*SAMPLES != len(pcm):
        raise ValueError('音声とフレーム数が不一致')
    dry_file = root/'audio'/f'{stem}_dry.pcm'
    dry = (np.fromfile(dry_file, '<i2') if dry_file.exists()
           else pcm.astype(np.int32).mean(axis=1).astype('<i2'))
    if len(dry) != len(pcm):
        raise ValueError('RAYの音声長が不一致')
    for (speaker, _), frames in groupby(enumerate(trace), lambda p: (p[1]['sp'], p[1].get('chunk'))):
        frames = list(frames)
        clip = None
        if speaker == 'Ray':
            plan = [dict(shape=t['mouth'], start=j/FPS, end=(j+1)/FPS)
                    for j, (_, t) in enumerate(frames)]
            start = frames[0][0]*SAMPLES
            clip = Clip('Ray', frames[0][1]['cap'] or ' ', mouth_plan=plan,
                        pcm=dry[start:start+len(frames)*SAMPLES].tobytes())
            clip.phrase = frames[0][1].get('phrase',0)
        for i, t in frames:
            if clip:
                clip.take()
            expr = Expression(t['ep'], t['ei'], t['ef'], (), t.get('integrated', False)) if t['ep'] else None
            stage = Stage(language='ja', host_turn=True, speaker=speaker, host_speaking=t['hs'],
                          host_caption=t.get('host_caption',''), caption=t['cap'], mouth=t['mouth'],
                          acting=t['act'], pan=t['pan'], emotion=expr,
                          expression=t.get('expression','neutral'), motion=t.get('motion','none'))
            yield stage, pcm[i*SAMPLES:(i+1)*SAMPLES].tobytes(), clip

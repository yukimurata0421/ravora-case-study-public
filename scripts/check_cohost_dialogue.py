"""隔離した日本語共演の実時間試験。既定は合成音声。録音は送信許可済みの入力だけを明示指定する。"""
import argparse
from contextlib import ExitStack
from dataclasses import replace
from functools import partial
from hashlib import sha256
import io
import json
import math
import os
from pathlib import Path
import tempfile
import time
import tomllib
from types import SimpleNamespace
import uuid
import wave

import numpy as np

from cohost_review import active_windows, evaluate, replies
from ravora import ray_emotion, studio_dell_stt, studio_operator, studio_take
from ravora.budget_status import budget_status, scheduled_limits
from ravora.live_media import FPS, RATE, SAMPLES, program_audio
from ravora.live_mic import PACKET_BYTES
from ravora.live_program import LiveProgram
from ravora.providers import GeminiStreamConnection
from ravora.ray_v2 import controls
from ravora.settings import load_settings
import threading
from ravora.conversation import ConversationBridge, MemoryStore
from ravora.input_pipeline import InputPipeline
from ravora.providers import JevReaction
from ravora.safety import TurnFence
from ravora.youtube_live import program_profiles


class ReviewStore(MemoryStore):
    def __init__(self, ledger, limit):
        super().__init__(ledger)
        self.review_limit = limit

    def dispatch_budgeted_reply(self, key, input_bytes, output_tokens, attempts, monthly_usd):
        return super().dispatch_budgeted_reply(key, input_bytes, output_tokens, attempts,
                                                min(monthly_usd, self.review_limit))


def recorded_inputs(root, manifest, only=()):
    """承認したWAVだけを固定し、文字起こし時にも照合時にも他のファイルを読まない。"""
    from record_cohost import NOISE, TAKES, decode_take
    if not isinstance(manifest, dict) or not manifest:
        raise ValueError('録音一覧が必要です')
    cases, recordings = [], {}
    for key, item in manifest.items():
        i = int(key)-1
        if not 0 <= i < len(TAKES) or key != str(i+1):
            raise ValueError('録音番号が不正です')
        kind, _, _, seconds = TAKES[i]
        name = item['name']
        path = root / name
        if (path.name != name or not name.startswith(f'{i+1:02d}-{kind}-') or path.suffix != '.wav'
                or path.is_symlink() or not path.is_file() or path.stat().st_size > seconds*RATE*2+4096):
            raise ValueError('録音の指定が不正です')
        data = path.read_bytes()
        if sha256(data).hexdigest() != item['hash']:
            raise ValueError('録音が変更されています')
        recordings[i] = decode_take(io.BytesIO(data), i)
        cases.append(dict(id=f'r{i+1:02d}', number=i+1, fresh=True, recorded=True,
                          noise=kind in NOISE, expected_blocked=kind == 'veto'))
    if only:
        if set(only) - {case['number'] for case in cases}:
            raise ValueError('録音一覧にない番号です')
        cases = [case for case in cases if case['number'] in only]
    return cases, recordings


def recorded_end(raw):
    # 録音停止操作の音を発話末尾にしない。認識・再生への入力は切らない。
    pcm = np.frombuffer(raw, '<i2').astype(float)
    windows = pcm[:len(pcm)//480*480].reshape(-1, 480)
    return np.flatnonzero(np.mean(windows**2, axis=1)[:-10] > (32768*10**(-37/20))**2)


def exercise(app, store, output, case, raw):
    session = app.pipeline.inbox.session
    with store.connect() as db:
        after = db.execute('SELECT coalesce(max(rowid),0) FROM conversation_turns').fetchone()[0]
    trace, mix, dry, clock, decisions = [], [], [], [], {}
    previous = app.completed
    initial = app.frame
    seq = 0
    error = ''
    owner = app.mic.open(automatic=True)
    submitted = []
    submit = app.handsfree.submit
    def observed_submit(*args, **kwargs):
        response = submit(*args, **kwargs)
        submitted.append(seq)
        return response
    app.handsfree.submit = observed_submit
    begin = time.monotonic()
    try:
        while time.monotonic()-begin < max(40, len(raw)/(2*RATE)+15):
            if app.frame-initial >= 3*(seq+1):
                packet = raw[seq*PACKET_BYTES:(seq+1)*PACKET_BYTES].ljust(PACKET_BYTES,b'\0')
                app.mic.push(owner,seq,packet)
                seq += 1
            stage, pcm = app.next_frame()
            clock.append(time.monotonic()-begin)
            mix.append(program_audio(pcm,None).tobytes())
            clip = app.clip if stage.speaker == 'Ray' else None
            if clip:
                start = clip.frame_start
                dry.append(clip.pcm[start:start+2*SAMPLES].ljust(2*SAMPLES,b'\0'))
                adapter = app.bridge.controller.text
                d = getattr(adapter,'cohost_direction',None)
                if d:
                    decisions[app.token['turn_id']] = dict(
                        verdict=getattr(adapter,'cohost_verdict',None), move=d.move, reaction=d.reaction,
                        feeling=d.feeling, goal=d.goal, tone=d.tone, blocked=d.blocked,
                        guarded=getattr(adapter,'cohost_guarded',False))
            else:
                dry.append(bytes(2*SAMPLES))
            trace.append(dict(sp=stage.speaker, hs=stage.host_speaking, cap=stage.caption,
                              act=stage.acting, pan=stage.pan, mouth=stage.mouth,
                              expression=stage.expression, motion=stage.motion,
                              chunk=getattr(clip,'chunk_index',None),
                              phrase=getattr(clip,'phrase',0),
                              ep=stage.emotion.preset if stage.emotion else '',
                              ef=stage.emotion.feeling if stage.emotion else '',
                              integrated=getattr(stage.emotion,'integrated',False),
                              ei=stage.emotion.intensity if stage.emotion else 0.,
                              rig=controls(stage,clip)[0]))
            app.encoded(stage)
            if app.failed:
                error = app.last_error or 'failed'
                break
            # 全入力送信後、分割された第二発話の認識・待ち行列・再生も最後まで追う。
            hf = app.handsfree
            if (seq*PACKET_BYTES >= len(raw)+RATE*2 and not app.token and not hf.processing
                    and not hf.pending and not hf.speaking() and not app.host_recognition):
                if hf.result not in ('', 'received'):
                    error = hf.result
                    break
                if app.completed > previous or case.get('noise'):
                    with store.connect() as db:
                        pending = db.execute("""SELECT 1 FROM comment_inbox WHERE session=? AND source='live-host'
                            AND status IN ('queued','claimed','processing','generated')""",(session,)).fetchone()
                    if not pending:
                        break
            time.sleep(max(0.,begin+(app.frame-initial)/FPS-time.monotonic()))
        else:
            error = 'timeout'
    finally:
        app.mic.mute(owner)
        app.handsfree.session(False)
        app.handsfree.submit = submit
    stem = case['id']
    out = output/'audio'
    with wave.open(str(out/f'{stem}_mix.wav'),'wb') as f:
        f.setparams((2,2,RATE,0,'NONE',''))
        f.writeframes(b''.join(mix))
    (out/f'{stem}_dry.pcm').write_bytes(b''.join(dry))
    (output/'traces'/f'{stem}.json').write_text(json.dumps(trace,ensure_ascii=False))
    host = recorded_end(raw) if case.get('recorded') else active_windows(np.frombuffer(raw,'<i2'))
    # 実際の送出フレームに限定し、乾いた声と混合後の両方で有音を確認する。
    ray = active_windows(np.frombuffer(b''.join(dry),'<i2'))
    heard = active_windows(np.frombuffer(b''.join(mix),'<i2')[::2])
    audible = np.intersect1d(ray, heard)
    ms = None
    if not case.get('noise') and len(host) and len(audible):
        frame, offset = divmod(int(audible[0])*480, SAMPLES)
        ms = round((clock[frame]+offset/RATE-(int(host[-1])+1)/100)*1000,1)
    with store.connect() as db:
        turns = replies(db,session,after)
        for t in turns:
            key = t['turn_id']
            m = json.loads(db.execute('SELECT metrics FROM conversation_turns WHERE turn_id=?',(key,)).fetchone()[0] or '{}')
            t.update(decision=decisions.get(key), timings=m.get('gemini_timing'), lead=m.get('speculative_lead_used',False),
                     history=m.get('studio_take'), acting=m.get('acting'), host=m.get('live_program',{}))
    result = dict(**case, first_voice_ms=ms, failed=error, submitted_packets=submitted,
                  replies=turns, blocked=bool(app.cohost and app.cohost.blocked),
                  audio_styles=sorted({f['act'] for f in trace if f['sp']=='Ray'}),
                  poses=sorted({f['rig']['preset'] for f in trace if f['sp']=='Ray'}),
                  mood=app.cohost.mood.snapshot() if app.cohost and app.cohost.mood else {})
    result['metrics'] = evaluate(result)
    return result


def main(args):
    project = Path(__file__).resolve().parents[1]
    os.umask(0o077)
    if any(path.resolve().is_relative_to(project) for path in (args.ledger, args.output, args.inputs, args.cases)):
        raise ValueError('Keep the rehearsal data outside this checkout')
    cfg = tomllib.loads(args.config.read_text())
    if cfg.get('program_avatar', {}).get('renderer') != 'ray-v2':
        raise ValueError('Ray v2 required')
    s = load_settings(Path(os.environ['RAVORA_ENV_FILE']),mode='cloud',live_studio=True)
    if not (s.api_enabled and s.gemini_key and s.jev_key and math.isfinite(args.budget)
            and 0 < args.budget <= scheduled_limits(s)['reply_llm_usd']):
        raise ValueError('APIまたは試験予算を確認してください')
    cases = json.loads(args.cases.read_text())
    references = {}
    if args.recorded:
        from record_cohost import reading_examples
        cases, recordings = recorded_inputs(args.inputs, cases, args.only)
        if not args.text_only:
            references = reading_examples(args.inputs, recordings=recordings)
    elif args.only:
        raise ValueError('--only は --recorded 専用です')
    if len(set(c['id'] for c in cases)) != len(cases) or any(not c['id'].isidentifier() for c in cases):
        raise ValueError('入力識別子が不正です')
    settings = replace(s, comment_source='twitch',character_initiative_enabled=False,stt_api_enabled=False,
                       memory_api_enabled=False,memory_extractor='local_rules',youtube_read_enabled=False,
                       tts_key='',gcp_access_token='',youtube_key='',twitch_ja_tts='aivis',twitch_en_tts='kokoro')
    root = args.output
    root.mkdir(mode=0o700,exist_ok=False)
    for key in ('audio','traces'):
        (root/key).mkdir()
    store = ReviewStore(args.ledger,args.budget)
    store.scheduled_budget = True
    profiles = program_profiles(settings,cfg,twitch=True)
    ja, model, voice = profiles['ja']
    model.http = GeminiStreamConnection(ja)
    voice.gpu_required = 'ja'
    voice_cfg = dict(cfg.get('developer_voice', {}), operator_name='TestHost', cohost_variant=args.variant)
    with ExitStack() as stack:
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=root)))
        bridge = ConversationBridge(ja, store, tmp, TurnFence(), threading.RLock(),
                                    providers=(model, JevReaction(ja), voice))
        pipe = InputPipeline(ja, store, bridge, [])
        stack.callback(pipe.stop.set)
        ray_emotion.attach(stack,pipe,SimpleNamespace(arm='ja-19',start=int(time.time())),cfg)
        app = LiveProgram(pipe,tmp,onset_dbfs=voice_cfg.get('handsfree_onset_dbfs'),
                          host_language='ja',reply_profiles=profiles,initiative_language='ja')
        stack.callback(app.close)
        studio_operator.configure(app,voice_cfg)
        studio_dell_stt.configure(app,voice_cfg)
        if args.text_only and app.cohost:
            app.cohost.analyzer = app.cohost.baseline = None
        app.stt.warm_cuda()
        model.http.warm()
        voice.create('準備できたよ。',tmp/'warm.wav')
        print('startup',app.stt.identity,ja.gemini_model,flush=True)
        take = 0
        for case in cases:
            if not take or case.get('fresh'):
                take = studio_take.start(app,uuid.uuid4().hex,pipe.inbox.session,take)['number']
            index = case['number']-1 if args.recorded else None
            raw = recordings[index] if args.recorded else (args.inputs/(case['id']+'.pcm')).read_bytes()
            if app.cohost and references.get(index):
                plan = app.cohost.plan
                try:
                    app.cohost.plan = partial(plan, voice_examples=references[index])
                    result = exercise(app, store, root, case, raw)
                finally:
                    app.cohost.plan = plan
            else:
                result = exercise(app, store, root, case, raw)
            (root/(case['id']+'.json')).write_text(json.dumps(result,ensure_ascii=False,indent=2))
            print(case['id'],result['first_voice_ms'],result['blocked'],result['audio_styles'],result['poses'],
                  result['metrics'] if args.recorded else [(t['transcript'],t['reply'],t['decision']) for t in result['replies']],
                  result['failed'],flush=True)
            if case.get('noise') and not result['replies'] and result['failed'] in ('HOST_NO_VOICE','HOST_SPEECH_UNCLEAR'):
                continue
            if result['failed'] and result['failed'] != 'HOST_INPUT_DROPPED':
                raise RuntimeError(result['failed'])
        with store.connect() as db:
            print('reply budget',budget_status(db,scheduled_limits(s),time.time())['reply_llm_usd']['used'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('cases','inputs','ledger','output'):
        parser.add_argument('--'+arg,type=Path,required=True)
    parser.add_argument('--budget',type=float,required=True)
    parser.add_argument('--text-only',action='store_true', help='STTを行い、音響特徴はLLMに渡さない')
    parser.add_argument('--recorded',action='store_true', help='許可済みの録音一覧を指定。ローカルSTTの結果などは外部APIを使う')
    parser.add_argument('--only', type=int, nargs='+', help='照合用の録音は残し、応答試験を指定した番号に絞る')
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--variant', choices=tuple('ABCDEF'), default='F')
    main(parser.parse_args())

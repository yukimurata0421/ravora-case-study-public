"""Offline local STT in one owned process, with cancellation and a hard deadline."""
import hashlib
import io
import json
import multiprocessing as mp
import os
from pathlib import Path
import threading
import time
import wave

from ravora.adapters.errors import ProviderError

ROOT=Path.cwd()
MANIFEST = Path(__file__).with_name('stt-model.json')
SMALL_MANIFEST = Path(__file__).with_name('stt-small.json')

# 公開の固有名と用語だけを手がかりにする。拒否・許可の文や以前の発言は渡さない。
COHOST_VOCABULARY = 'レイ、配信、GPU、応答速度、何秒、採点、冗談、ツッコミ、ツッコむ、小声。'
SMALL_REVISION = '536b0662742c02347bc0e980a01041f333bce120'
SMALL_VOCABULARY = (
    'レイ、配信、GPU、グラボ、VRAM、応答速度、待ち時間、音楽、テスト、ベンチマーク、'
    '採点、冗談、ツッコミ、ツッコむ、いじる、からかう、小声、合図、相談、真剣。'
)
SMALL_HOTWORDS = 'レイ 冗談 ツッコミ いじる からかう GPU テスト 合図 小声 応答速度 相談'
REDECODE_LOGPROB_THRESHOLD = -0.50


def verify_model(directory):
    path=Path(directory)
    if not path.is_absolute():path=ROOT/path
    path=path.resolve()
    # Installed releases link the shared assets directory. Only resolve that
    # boundary; links inside stt must never admit a model outside this tree.
    stt_root = (ROOT/'assets').resolve()/'stt'
    if not path.is_relative_to(stt_root) or not path.is_dir():raise ProviderError('LOCAL_STT_MODEL_MISSING')
    try:
        manifest=json.loads((SMALL_MANIFEST if path == stt_root/'small' else MANIFEST).read_text())
        for name in ('model.bin','config.json','tokenizer.json','vocabulary.txt'):
            item=manifest['files'][name];file=path/name
            if file.is_symlink() or not file.is_file() or file.stat().st_size!=item['bytes']:raise ValueError()
            # Check the large weight once per worker lifetime, without an unbounded read.
            digest=hashlib.sha256()
            with file.open('rb') as stream:
                while block:=stream.read(1024*1024):digest.update(block)
            if digest.hexdigest()!=item['sha256']:raise ValueError()
        revision=manifest['revision']
        if not isinstance(revision,str) or len(revision)!=40:raise ValueError()
        if path == stt_root/'small' and revision != SMALL_REVISION:raise ValueError()
    except (OSError,ValueError,KeyError,TypeError):raise ProviderError('LOCAL_STT_MODEL_INTEGRITY_FAILED') from None
    return path,revision


def _worker(pipe,options):
    # No LLM/TTS credential is passed to this process. Prevent implicit hub fetches.
    for name in list(os.environ):
        if any(part in name for part in ('API_KEY','ACCESS_TOKEN','CREDENTIALS_DIRECTORY','STREAM_KEY')):os.environ.pop(name,None)
    os.environ.update({'HF_HUB_OFFLINE':'1','TRANSFORMERS_OFFLINE':'1','OMP_NUM_THREADS':'1','OPENBLAS_NUM_THREADS':'1','MKL_NUM_THREADS':'1'})
    gpu = options.get('gpu', False)
    if not gpu:
        os.environ['CUDA_VISIBLE_DEVICES'] = ''
    else:
        os.environ.setdefault('CUDA_MODULE_LOADING', 'LAZY')
    try:
        if gpu:
            from ravora.ray_cuda import load_speech_libraries
            load_speech_libraries()
        from faster_whisper import WhisperModel
        import numpy as np
        started=time.monotonic();path,revision=verify_model(options['model_path'])
        vocabulary = SMALL_VOCABULARY if revision == SMALL_REVISION else COHOST_VOCABULARY
        hotwords = SMALL_HOTWORDS if revision == SMALL_REVISION else None
        device, compute = ('cuda', 'int8_float32') if gpu else ('cpu', 'int8')
        model=WhisperModel(str(path),device=device,compute_type=compute,cpu_threads=1,num_workers=1,local_files_only=True)
        if gpu and (model.model.device != device or model.model.compute_type != compute):
            raise ProviderError('LOCAL_STT_CUDA_REQUIRED')
        identity={'engine':'faster-whisper','device':model.model.device,'compute_type':model.model.compute_type,
            'cpu_threads':1,'model_revision':revision,'load_seconds':round(time.monotonic()-started,4)}
        pipe.send({'ready':True,'identity':identity})
        while True:
            request=pipe.recv()
            if request is None:break
            language,pcm,cohost=request
            audio=np.frombuffer(pcm,dtype=np.float32).copy();started=time.monotonic()
            studio = language == 'ja' and cohost
            beam = options.get('japanese_beam_size',1) if language=='ja' else 1

            def run_decode(use_beam):
                kw = dict(
                    language=None if language=='auto' else language,
                    beam_size=use_beam,
                    # GPU共演では字幕は発話単位。不要な単語アラインメントを行わない。
                    initial_prompt=vocabulary if studio else None,
                    without_timestamps=studio,
                    best_of=1, temperature=0., condition_on_previous_text=False,
                    word_timestamps=not (studio and gpu),
                    # Both paths already have the microphone and RMS gates. Silero here runs on CPU.
                    vad_filter=not gpu,
                    vad_parameters={'threshold':options['vad_probability'],'neg_threshold':options['vad_probability']-.15,
                        'min_speech_duration_ms':options['min_speech_ms'],'min_silence_duration_ms':options['silence_ms'],
                        'speech_pad_ms':options['pad_ms'],'max_speech_duration_s':30},
                    no_speech_threshold=options['no_speech'], log_prob_threshold=options['log_probability'],
                    compression_ratio_threshold=options['compression'], max_new_tokens=256,
                )
                if studio and hotwords:
                    kw['hotwords'] = hotwords
                generator, dec_info = model.transcribe(audio, **kw)
                out_segs = []
                rej = 0
                for segment in generator:
                    if len(out_segs)>=128:raise ValueError('segment limit')
                    if segment.no_speech_prob>options['no_speech'] or segment.avg_logprob<options['log_probability'] or segment.compression_ratio>options['compression']:
                        rej+=1;continue
                    out_segs.append({'text':segment.text,'start':segment.start,'end':segment.end,
                        'avg_logprob':segment.avg_logprob,'no_speech_prob':segment.no_speech_prob,'compression_ratio':segment.compression_ratio,
                        'words':[{'word':w.word,'start':w.start,'end':w.end,'probability':w.probability} for w in (segment.words or [])][:256]})
                return out_segs, dec_info, rej

            segments, info, rejected = run_decode(beam)
            mean_lp = sum(s['avg_logprob'] for s in segments) / len(segments) if segments else -2.0
            redecoded = False
            # 低信頼度時のみビーム幅を広げて再評価する（高信頼度時は追加遅延0）。
            if studio and gpu and beam < 5 and (not segments or mean_lp < REDECODE_LOGPROB_THRESHOLD):
                segs2, info2, rej2 = run_decode(5)
                redecoded = True
                mean_lp2 = sum(s['avg_logprob'] for s in segs2) / len(segs2) if segs2 else -2.0
                if segs2 and (not segments or mean_lp2 > mean_lp + 0.03):
                    segments, info, rejected, mean_lp = segs2, info2, rej2, mean_lp2
            if info.language_probability<options['language_probability']:segments=[]
            pipe.send({'segments':segments,'language':info.language,'language_probability':info.language_probability,
                'duration_after_vad':info.duration_after_vad,'rejected_segments':rejected,
                'redecoded':redecoded,'mean_logprob':round(mean_lp, 4),
                'decode_seconds':round(time.monotonic()-started,4),'identity':identity})
    except (EOFError,BrokenPipeError):pass
    except ProviderError as exc:
        try:pipe.send({'error':str(exc)})
        except (EOFError,BrokenPipeError,OSError):pass
    except ModuleNotFoundError:
        try:pipe.send({'error':'LOCAL_STT_DEPENDENCY_MISSING'})
        except (EOFError,BrokenPipeError,OSError):pass
    except Exception:
        try:pipe.send({'error':'LOCAL_STT_ENGINE_FAILED'})
        except (EOFError,BrokenPipeError,OSError):pass
    finally:pipe.close()


class LocalSTT:
    provider='local_cpu'
    model_id='faster-whisper-base-int8'
    japanese_beam_size = 1

    def __init__(self,settings,*,japanese_beam_size=1,gpu=False):
        self.gpu = gpu
        if gpu:
            self.provider = 'local_cuda'
        if type(japanese_beam_size) is not int or not 1 <= japanese_beam_size <= 5:
            raise ValueError('INVALID_LOCAL_STT_BEAM_SIZE')
        self.japanese_beam_size = japanese_beam_size
        self.s=settings;self.usage={};self.process=None;self.pipe=None;self.identity={};self.lock=threading.Lock()

    def _receive(self,deadline,cancel):
        while time.monotonic()<deadline:
            if cancel and cancel.is_set():raise ProviderError('LOCAL_STT_CANCELLED')
            if self.pipe.poll(.05):
                try:value=self.pipe.recv()
                except (OSError,EOFError):raise ProviderError('LOCAL_STT_WORKER_EXITED') from None
                if value.get('error'):raise ProviderError(value['error'])
                return value
            if not self.process.is_alive():raise ProviderError('LOCAL_STT_WORKER_EXITED')
        raise ProviderError('LOCAL_STT_TIMEOUT')

    def _stop(self):
        if self.process:
            if self.process.is_alive():self.process.terminate()
            self.process.join(timeout=1)
            if self.process.is_alive():self.process.kill();self.process.join(timeout=1)
        if self.pipe:self.pipe.close()
        self.pipe=None;self.process=None;self.identity={}

    def transcribe(self,packet,*,cancel=None,language=None,cohost=False):
        from ravora.airband_vad import analyze
        import numpy as np
        language = self.s.stt_language if language is None else language
        if language not in ('ja','en','auto'):
            raise ProviderError('INVALID_STT_LANGUAGE')
        with self.lock:
            started=time.monotonic();deadline=started+self.s.stt_timeout
            with wave.open(io.BytesIO(packet.data)) as wav:audio=np.frombuffer(wav.readframes(wav.getnframes()),dtype='<i2').astype(np.float32)/32768
            vad=analyze(audio,self.s.vad_config())
            diagnostics={'vad':vad.diagnostics,'device':'cuda' if self.gpu else 'cpu',
                         'compute_type':'int8_float32' if self.gpu else 'int8','cpu_threads':1,'engine_invoked':False}
            self.usage={'response_model':self.model_id,'local_diagnostics':diagnostics}
            if not len(vad.audio):
                diagnostics.update({'elapsed_seconds':round(time.monotonic()-started,4),'reason':'RMS_VAD_NO_SPEECH'})
                return {'text':'','language':'und','speech':False,'segments':[]}
            options={'model_path':self.s.stt_model_path,'vad_probability':self.s.stt_vad_probability,
                'min_speech_ms':self.s.stt_min_speech_ms,'silence_ms':self.s.stt_silence_ms,'pad_ms':self.s.stt_pad_ms,
                'no_speech':self.s.stt_no_speech,'log_probability':self.s.stt_log_probability,
                'compression':self.s.stt_compression,'language_probability':self.s.stt_language_probability,
                'japanese_beam_size':self.japanese_beam_size,'gpu':self.gpu}
            try:
                if not self.process or not self.process.is_alive():
                    self._stop();context=mp.get_context('spawn');parent,child=context.Pipe()
                    self.pipe=parent;self.process=context.Process(target=_worker,args=(child,options),name='ravora-local-stt',daemon=True)
                    self.process.start();child.close();ready=self._receive(deadline,cancel);self.identity=ready['identity']
                    if self.identity.get('model_revision') == SMALL_REVISION:
                        self.model_id = 'faster-whisper-small-int8'
                        self.usage['response_model'] = self.model_id
                if self.gpu and self.identity.get('device') != 'cuda':
                    raise ProviderError('LOCAL_STT_CUDA_REQUIRED')
                self.pipe.send((language,vad.audio.tobytes(),cohost));value=self._receive(deadline,cancel)
            except (OSError,EOFError):
                self._stop();raise ProviderError('LOCAL_STT_WORKER_EXITED') from None
            except ProviderError:
                self._stop();raise
            segments=[]
            for segment in value['segments']:
                a=vad.original_time(segment['start']);b=vad.original_time(segment['end'],end=True)
                if not (0<=a<b<=packet.duration+.001):raise ProviderError('INVALID_LOCAL_STT_TIMESTAMPS')
                words=[]
                for word in segment['words']:
                    words.append({**word,'start':round(vad.original_time(word['start']),6),'end':round(vad.original_time(word['end'],end=True),6)})
                segments.append({**segment,'start':round(a,6),'end':round(b,6),'words':words})
            text=''.join(s['text'] for s in segments).strip()
            if len(text)>1000:raise ProviderError('LOCAL_TRANSCRIPT_TOO_LONG')
            diagnostics.update({**value['identity'],'engine_invoked':True,'decode_seconds':value['decode_seconds'],'elapsed_seconds':round(time.monotonic()-started,4),
                'language':value['language'],'language_probability':value['language_probability'],'duration_after_vad':value['duration_after_vad'],
                'rejected_segments':value['rejected_segments'],'redecoded':bool(value.get('redecoded',False)),
                'mean_logprob':value.get('mean_logprob'),
                'vad_probability':self.s.stt_vad_probability,'no_speech_threshold':self.s.stt_no_speech,
                'log_probability_threshold':self.s.stt_log_probability,'compression_ratio_threshold':self.s.stt_compression,
                # Keep timing/confidence evidence without duplicating words after source expiry.
                'segments':[{k:([{x:y for x,y in w.items() if x!='word'} for w in v] if k=='words' else v) for k,v in s.items() if k!='text'} for s in segments]})
            return {'text':text,'language':value['language'] if text else 'und','speech':bool(text),'segments':segments}

    def warm_cuda(self):
        from ravora.stt import AudioPacket
        if not self.gpu:
            raise ProviderError('LOCAL_STT_CUDA_REQUIRED')
        # An offline fixture exercises the kernels before opening the publisher.
        probe = ROOT/'assets/stt/fixtures/jfk.wav'
        result = self.transcribe(AudioPacket.parse(probe.read_bytes()), language='en')
        if not result['speech'] or self.identity.get('device') != 'cuda':
            raise ProviderError('LOCAL_STT_CUDA_UNAVAILABLE')

    def close(self):
        with self.lock:
            if self.pipe and self.process and self.process.is_alive():
                try:
                    self.pipe.send(None)
                    self.process.join(timeout=1)
                except (BrokenPipeError, EOFError, OSError):
                    pass
            self._stop()

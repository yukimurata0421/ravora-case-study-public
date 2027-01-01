"""Local CPU-only acoustic measurement for the authenticated developer microphone.

Physical measurements and optional Japanese SER run independently. Neither
worker stores audio or updates a speaker profile.
"""
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
import io
import math
from statistics import median
import re
import threading
import time
import wave

import numpy as np

from ravora.host_ser import Recognizer

RATE = 16000
HOP = RATE // 50


@dataclass(frozen=True)
class Features:
    rms: float
    dbfs: float
    pitch: float
    span_st: float
    contour: str
    speech_seconds: float
    pause_ms: int
    emphasis: bool
    pulsed: bool
    airy_tail: bool
    voiced_fraction: float = 1.
    brightness_db: float = -10.
    energy_range_db: float = 0.
    pause_ratio: float = 0.
    expression: str = field(default='', repr=False)
    pitch_path: tuple = ()
    energy_path: tuple = ()
    onset_pitch_st: float | None = None
    onset_energy_db: float | None = None
    onset_pause_ms: int | None = None
    reply_gap_ms: int | None = None


def samples(data):
    with wave.open(io.BytesIO(data)) as stream:
        if (stream.getframerate(), stream.getnchannels(), stream.getsampwidth()) != (RATE, 1, 2):
            raise ValueError('EXPECTED_16K_MONO_PCM')
        pcm = np.frombuffer(stream.readframes(stream.getnframes()), dtype='<i2').astype(np.float32) / 32768
    return pcm


def analyze(data):
    """Measure objective acoustic features from a 16 kHz mono 16-bit PCM WAV."""
    pcm = samples(data)
    if len(pcm) < HOP * 15 or np.max(np.abs(pcm), initial=0.) < .004 or np.mean(np.abs(pcm) >= .99) > .02:
        return None
    blocks = pcm[:len(pcm)//HOP*HOP].reshape(-1, HOP)
    rms = np.sqrt(np.mean(blocks*blocks, axis=1) + 1e-12)
    db = 20 * np.log10(rms)
    # 定常雑音を発話に含めると、無音の間が消え、有声率も過小になる。
    # 低い側の10%点で床を推定。間のない発話では閾値の増加を制限する。
    floor, loud = np.quantile(rms, [.10, .95])
    threshold = max(.002, float(loud) * .06, min(float(floor) * 1.7, float(loud) * .32))
    active = np.flatnonzero(rms >= threshold)
    # 録音操作の短い打音と、その後の待ち時間を発話内の休止に含めない。
    # 180ms中120ms以上続く強い部分の両端に120msずつ余裕を持たせる。
    # 途中の間と原音は維持する。持続区間が取れない短い発話はそのまま。
    envelope = rms >= max(threshold, .32 * loud)
    sustained = np.convolve(envelope.astype(np.int8), np.ones(9, dtype=np.int8), mode='same')
    core = np.flatnonzero(sustained >= 6)
    if len(core) >= 8 and core[-1] - core[0] >= 15:
        active = active[(active >= core[0]-6) & (active <= core[-1]+6)]
    if active.size < 10:
        return None
    start, stop = int(active[0]), int(active[-1]) + 1
    gaps = np.diff(active) - 1
    pause = int(gaps.max(initial=0)) * 20
    # Normalized FFT correlation with earliest-strong-peak selection avoids octave jumps.
    offsets = active[active < len(blocks) - 1]
    if offsets.size > 180:
        offsets = offsets[np.linspace(0, offsets.size - 1, 180, dtype=int)]
    if offsets.size < 5:
        return None
    frames = np.lib.stride_tricks.sliding_window_view(pcm, 2*HOP)[offsets*HOP].copy()
    frames -= frames.mean(axis=1, keepdims=True)
    spectrum = np.fft.rfft(frames, n=1024)
    corr = np.fft.irfft(np.abs(spectrum)**2, n=1024)[:, :251]
    energy = np.pad(np.cumsum(frames*frames, axis=1), ((0, 0), (1, 0)))
    scale = energy[:, -1:] - energy[:, :251]
    corr /= np.sqrt(np.maximum(1.e-12, scale * energy[:, :-252:-1]))
    peaks = (corr[:, 1:-1] > corr[:, :-2]) & (corr[:, 1:-1] >= corr[:, 2:])
    peaks[:, :34] = False
    valid = peaks & (corr[:, 1:-1] >= np.maximum(.56, .91 * np.max(corr[:, 35:250], axis=1, keepdims=True)))
    voiced = valid.any(axis=1)
    if voiced.sum() < max(5, len(voiced) * .20):
        return None
    lags = valid[voiced].argmax(axis=1) + 1
    pitches = RATE / lags
    pitch = float(np.median(pitches))
    semitones = 12 * np.log2(pitches / pitch)
    width = max(2, len(pitches) // 4)
    delta = float(np.median(semitones[-width:]) - np.median(semitones[:width]))
    trend = 'rising' if delta > 2 else 'falling' if delta < -2 else 'level'
    span = float(np.ptp(np.quantile(semitones, [.1, .9])))
    pulsed = bool(np.count_nonzero((gaps >= 3) & (gaps <= 10)) >= 2 and (stop - start) <= 75)
    tail = offsets >= stop - 10
    airy = bool(tail.sum() >= 3 and voiced[tail].mean() < .35 and float(np.median(db[offsets[tail]])) < float(np.median(db[active])) - 4.)
    # 発話中の時間で三分割する。休止を飛ばして前後の母音を同じ時点に寄せない。
    # 短い声・無声区間は補間せず棄却。絶対的な声の高さやマイクゲインは送らない。
    thirds = 3 * (offsets[voiced] - start) // (stop - start)
    pitch_path = energy_path = ()
    if stop-start >= 33 and np.bincount(thirds, minlength=3).min() >= 4:
        levels = db[offsets[voiced]]
        levels = levels - np.median(levels)
        pitch_path = tuple(round(float(np.median(semitones[thirds == i]))) for i in range(3))
        energy_path = tuple(round(float(np.median(levels[thirds == i]))) for i in range(3))
    # 出だしの320msを、その後の同じ発話の有声部と比較。録音開始時の余白は使わない。
    voiced_at = offsets[voiced]
    opening = voiced_at < start + 16
    onset_pitch = onset_energy = onset_pause = None
    if opening.sum() >= 4 and (~opening).sum() >= 6:
        def contrast(values):
            return round(float(np.median(values[opening]) - np.median(values[~opening])), 1)
        onset_pitch = contrast(semitones)
        onset_energy = contrast(db[voiced_at])
    # 「ねえ…本当に？」など。冒頭の短い声の直後と中盤の長い間を区別する。
    for i in np.flatnonzero((gaps >= 7) & (active[:-1] - start < 50)):
        if (voiced_at <= active[i]).sum() >= 4 and (voiced_at > active[i]).sum() >= 4:
            onset_pause = int(gaps[i]) * 20
            break
    # Vectorized spectral brightness (high 1.8-6.0 kHz vs low 0.1-1.2 kHz) on voiced frames
    freqs = np.fft.rfftfreq(1024, 1.0 / RATE)
    mag2 = np.abs(spectrum[voiced]) ** 2
    lo_e = np.sum(mag2[:, (freqs >= 100) & (freqs <= 1200)], axis=1) + 1e-12
    hi_e = np.sum(mag2[:, (freqs >= 1800) & (freqs <= 6000)], axis=1) + 1e-12
    brightness_db = float(np.median(10.0 * np.log10(hi_e / lo_e)))
    energy_range_db = float(np.quantile(db[active], .95) - np.median(db[active]))
    pause_ratio = float(np.sum(gaps[gaps > 0]) / max(1, stop - start))
    return Features(float(np.sqrt(np.mean(pcm**2))), float(np.median(db[active])), pitch, span, trend,
                    (stop-start)/50, pause, bool(energy_range_db > 9), pulsed, airy,
                    float(voiced.mean()), round(brightness_db, 2), round(energy_range_db, 2), round(pause_ratio, 3),
                    pitch_path=pitch_path, energy_path=energy_path, onset_pitch_st=onset_pitch,
                    onset_energy_db=onset_energy, onset_pause_ms=onset_pause)


def relative(value, threshold, labels):
    return labels[0] if value < -threshold else labels[2] if value > threshold else labels[1]


def tolerance(deviations, floor):
    # 変動の大きな話者では通常範囲を広げる。少数例・単発の外れ値には追従しない。
    return max(floor, 2 * median(abs(d) for d in deviations)) if len(deviations) >= 6 else floor


def delivery_point(f):
    if not f or f.voiced_fraction < .50 or not .65 <= f.speech_seconds <= 5 or f.pitch <= 0:
        return None
    # 半音単位で比較し、マイクゲインや語句に左右される成分は弱く扱う。
    values = (12 * math.log2(f.pitch) / 1.5, f.brightness_db / 2, f.dbfs / 8,
              f.span_st / 8, f.energy_range_db / 10)
    return values if all(map(math.isfinite, values)) else None


def similar_delivery(current, examples):
    """本人が読み分けた別の文との比較。識別が曖昧な場合は何も返さない。"""
    return nearest_delivery(delivery_point(current), (
        (style, delivery_point(sample)) for style, sample in examples
        if sample is not current and style in ('plain', 'joy', 'annoyed', 'irony')))


def nearest_delivery(point, examples):
    if point is None:
        return ''
    distances = {}
    for style, other in examples:
        if other is not None:
            distances[style] = min(distances.get(style, math.inf), math.dist(point, other))
    nearest = sorted(distances, key=distances.get)
    if len(nearest) < 3:
        return ''
    best = distances[nearest[0]]
    if best > 1.25 or distances[nearest[1]] - best < .5:
        return ''
    return nearest[0]


class Baseline:
    """Session-only rolling medians. Compare before adding the current utterance.

    Returns purely physical/prosodic observations with explicit 'unknown' values
    whenever a speaker baseline is not yet established or the clip is too short.
    Zero word regexes and zero punctuation dependence.
    """
    def __init__(self):
        self.history = deque(maxlen=20)
        self.gaps = deque(maxlen=20)

    def observe_structured(self, features, text):
        """Return (cue_string, observation_dict) with objective acoustic observations only."""
        if features is None:
            return '', {'quality': 'unavailable', 'relative_pitch': 'unknown', 'relative_energy': 'unknown',
                        'relative_speech_rate': 'unknown', 'relative_brightness': 'unknown'}
        if features.voiced_fraction < .35 or features.speech_seconds < .35:
            return '', {'quality': 'weak_voicing', 'voiced_fraction': round(features.voiced_fraction, 2),
                        'speech_seconds': round(features.speech_seconds, 2),
                        'relative_pitch': 'unknown', 'relative_energy': 'unknown',
                        'relative_speech_rate': 'unknown', 'relative_brightness': 'unknown'}
        # Count lexical characters only so punctuation changes (e.g. '、') never affect speech rate.
        japanese = re.findall(r'[ぁ-ヿ一-龯々]', text or '')
        units = len(japanese) or len(re.findall(r"[a-zA-Z]+(?:'[a-z]+)?", text or ''))
        rate = (units / features.speech_seconds) if units >= 2 else None
        lang = 'ja' if japanese else 'en'
        obs = {
            'quality': 'good' if features.speech_seconds >= .65 and features.voiced_fraction >= .50 else 'short',
            'pitch_contour': features.contour,
            'pitch_span_st': round(features.span_st, 1),
            'internal_pause_ms': features.pause_ms,
            'pause_ratio': features.pause_ratio,
            'energy_range_db': features.energy_range_db,
            'emphasis_peaks': features.emphasis,
            'pulsed_bursts': features.pulsed,
            'airy_tail': features.airy_tail,
            'baseline_samples': len(self.history),
            'relative_pitch': 'unknown',
            'relative_energy': 'unknown',
            'relative_speech_rate': 'unknown',
            'relative_brightness': 'unknown',
        }
        cues = ['contour=' + features.contour]
        gap = features.reply_gap_ms
        if type(gap) is int and 0 <= gap <= 4000:
            obs['reply_gap_ms'] = gap
            cues.append(f'approx_reply_gap_ms={gap}')
            recent = [ms for language, ms in self.gaps if language == lang]
            if len(recent) >= 3:
                difference = round(gap - median(recent))
                obs['reply_gap_delta_ms'] = difference
                cues.append(f'vs_recent_gap_ms={difference:+d}')
            if obs['quality'] == 'good':
                self.gaps.append((lang, gap))
        if obs['quality'] == 'good' and features.onset_pitch_st is not None and features.onset_energy_db is not None:
            obs.update(onset_pitch_st=features.onset_pitch_st, onset_energy_db=features.onset_energy_db)
            cues.append(f'first 320ms vs rest={features.onset_pitch_st:+g}st/{features.onset_energy_db:+g}dB')
        if features.onset_pause_ms is not None:
            obs['onset_pause_ms'] = features.onset_pause_ms
            cues.append(f'pause_after_opening_ms={features.onset_pause_ms}')
        if obs['quality'] == 'good' and features.pitch_path and features.energy_path:
            obs.update(pitch_path_st=features.pitch_path, energy_path_db=features.energy_path)
            cues.append('start/mid/end vs utterance median: pitch(st)=' + '/'.join(map(str, features.pitch_path))
                        + ' energy(dB)=' + '/'.join(map(str, features.energy_path)))
        if features.pause_ms >= 200 and features.pause_ms != features.onset_pause_ms:
            cues.append(f'internal_pause_ms={features.pause_ms}')
        if features.span_st > 6:
            cues.append('wide_pitch_range')
        if features.emphasis:
            cues.append('energy_peaks')
        if features.pulsed:
            cues.append('short_separated_bursts')
        if features.airy_tail:
            cues.append('unvoiced_quiet_tail')
        history = [p for p in self.history if p[3] == lang]
        if len(history) >= 3:
            pitch = median(p[0] for p in history)
            level = median(p[1] for p in history)
            bright = median(p[4] for p in history)
            dp_st = 12 * math.log2(features.pitch / pitch)
            ddb = features.dbfs - level
            dbright = features.brightness_db - bright
            rp = relative(dp_st, tolerance([12*math.log2(p[0]/pitch) for p in history], 2.), ('low', 'usual', 'high'))
            re_ = relative(ddb, tolerance([p[1]-level for p in history], 4.), ('soft', 'usual', 'loud'))
            rb = relative(dbright, tolerance([p[4]-bright for p in history], 2.5), ('soft_dark', 'usual', 'tense_bright'))
            obs['relative_pitch'] = rp
            obs['relative_energy'] = re_
            obs['relative_brightness'] = rb
            obs['delta_pitch_st'] = round(dp_st, 2)
            obs['delta_energy_db'] = round(ddb, 2)
            obs['delta_brightness_db'] = round(dbright, 2)
            cues.append('relative_pitch=' + rp)
            cues.append('relative_energy=' + re_)
            # 「通常」の幅の内側にも話し方の差がある。話者の絶対値は出さない。
            if obs['quality'] == 'good':
                cues.append(f'vs recent median: pitch={round(dp_st*2)/2:+g}st energy={round(ddb):+d}dB')
            if rb != 'usual':
                cues.append('relative_brightness=' + ('bright' if rb == 'tense_bright' else rb))
            rates = [p[2] for p in history if p[2] is not None]
            if len(rates) >= 3 and rate is not None:
                typical = median(rates)
                rr = relative(rate / typical - 1, tolerance([r/typical-1 for r in rates], .23), ('slow', 'usual', 'fast'))
                obs['relative_speech_rate'] = rr
                cues.append('relative_text_rate=' + rr)
        else:
            cues.append('baseline=unknown')
        if obs['quality'] == 'good' and units >= 2 and features.pause_ms < 900:
            self.history.append((features.pitch, features.dbfs, rate, lang, features.brightness_db))
        return ', '.join(cues), obs

    def observe(self, features, text):
        cues, _ = self.observe_structured(features, text)
        return cues


class Analysis(Future):
    """発話単位のハンドル。見送り後に別発話の結果を参照する共有スロットは持たない。"""
    ser = None


class Analyzer:
    """各処理は最大1件。SERの混雑・遅延・失敗は物理観測を妨げない。"""
    def __init__(self, recognizer=None, *, review=None):
        self.review = review
        self.available = threading.BoundedSemaphore(1)
        self.ser_available = threading.BoundedSemaphore(1)
        self.recognizer = recognizer or Recognizer()

    def warmup(self):
        """起動処理を待たせずモデルだけを準備する。準備中の入力は物理観測のみ。"""
        return self._start_ser(None)

    def _start_ser(self, data, job=None):
        if not self.ser_available.acquire(blocking=False):
            return None
        future = Future()
        start = time.monotonic()
        review = self.review

        def work():
            try:
                if data is None:
                    candidate, status = '', self.recognizer.prepare()
                elif review is not None:
                    candidate, status = self.recognizer.infer(samples(data), review=lambda x, p: review.match(future, x, p))
                    if (status == 'uncertain' and getattr(self.recognizer, 'pretrained', False)
                            and job.done() and not job.cancelled() and not hasattr(future, 'uncertain')):
                        candidate = review.short_reply(future, job.result()[0])
                        if candidate:
                            status = 'ready'
                else:
                    candidate, status = self.recognizer.infer(samples(data))
            except Exception:
                candidate, status = '', 'failed'
            finally:
                self.ser_available.release()
            if not future.cancelled():
                future.set_result((candidate, status, round(1000*(time.monotonic()-start), 2)))

        try:
            threading.Thread(target=work, daemon=True, name='ray-host-ser').start()
        except RuntimeError:
            self.ser_available.release()
            return None
        return future

    def start(self, data, *, japanese=True):
        if not self.available.acquire(blocking=False):
            return None
        job = Analysis()
        start = time.monotonic()

        def work():
            try:
                result = analyze(data)
                ms = round(1000*(time.monotonic()-start), 2)
            except Exception:
                result = ms = None
            finally:
                self.available.release()
            if not job.cancelled():
                job.set_result((result, ms))

        try:
            threading.Thread(target=work, daemon=True, name='ray-host-acoustics').start()
        except RuntimeError:
            self.available.release()
            return None
        if japanese:
            job.ser = self._start_ser(data, job)
        return job

    @staticmethod
    def collect(job):
        if job is None:
            return None, {'status':'busy'}
        if not job.done() or job.cancelled():
            return None, {'status':'late'}
        features, ms = job.result()
        if features is not None and (features.voiced_fraction < .35 or features.speech_seconds < .35):
            features = None
        metrics = dict(status='ready' if features else 'failed' if ms is None else 'uncertain', ms=ms)
        if features and features.speech_seconds >= .65 and features.voiced_fraction >= .5:
            if job.ser is None:
                metrics['ser_status'] = 'skipped'
            elif not job.ser.done() or job.ser.cancelled():
                metrics['ser_status'] = 'late'
            else:
                candidate, status, elapsed = job.ser.result()
                metrics.update(ser_status=status, ser_ms=elapsed)
                if status == 'ready' and candidate:
                    features = replace(features, expression=candidate)
        return features, metrics


def relative_opening(features, acting):
    """感情の分類とは独立。発話の最初と最後の各1/3で、音高と音量が揃って動いた時だけ追従。"""
    if (features.voiced_fraction < .5 or features.speech_seconds < 1.
            or len(features.pitch_path) != 3 or len(features.energy_path) != 3):
        return ''
    pitch = features.pitch_path[-1] - features.pitch_path[0]
    energy = features.energy_path[-1] - features.energy_path[0]
    if pitch >= 3 and energy >= 3 and acting in ('normal', 'amused', 'surprised', 'delighted', 'proud'):
        return 'lift'
    if pitch <= -3 and energy <= -3 and acting in ('normal', 'warm', 'worried', 'serious', 'ironic'):
        return 'soft'
    return ''


def shape_opening(pcm, start_frame, rate, style):
    """先行合成済みの先頭1.2秒だけ強弱を付ける。再合成・長さや音高の変更はしない。"""
    if style not in ('amused', 'warm', 'lift', 'soft') or start_frame >= rate * 1.2:
        return pcm
    n = min(len(pcm)//2, round(rate * 1.2) - start_frame)
    samples = np.frombuffer(pcm, dtype='<i2', count=n).astype(np.float32)
    seconds = (np.arange(n) + start_frame) / rate
    if style in ('amused', 'lift'):
        # 出だしの山を少し強く。フルスケールに近いピークでは増幅を抑える。
        gain = np.interp(seconds, [0, .14, .4, .6, 1.2], [0, .20, 0, .10, 0])
        gain *= 1 - np.abs(samples) / 32768
    else:
        gain = np.interp(seconds, [0, .12, .45, 1.2], [0, -.22, -.15, 0])
    if style in ('lift', 'soft'):
        gain *= .4  # 物理値だけでは±9%未満。分類名や演技を割り当てない。
    data = np.rint(samples * (1 + gain)).astype('<i2')
    return data.tobytes() + pcm[2*n:]

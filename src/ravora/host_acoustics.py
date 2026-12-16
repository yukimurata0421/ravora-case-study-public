"""16 kHz ホスト音声だけの短期計測。波形、文字列、声の絶対値は外に出さない。"""
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass
import io
import math
import re
from statistics import median
import threading
import time
import wave

import numpy as np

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


def analyze(data):
    """40 ms windows at a 20 ms hop. Reject saturated or predominantly aperiodic input."""
    with wave.open(io.BytesIO(data)) as wav:
        if (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) != (RATE, 2, 1):
            return None
        pcm = np.frombuffer(wav.readframes(wav.getnframes()), '<i2').astype(np.float32) / 32768
    if len(pcm) < RATE // 5 or np.mean(np.abs(pcm) >= .999) > .01:
        return None
    blocks = pcm[:len(pcm)//HOP*HOP].reshape(-1, HOP)
    rms = np.std(blocks, axis=1)
    active = np.flatnonzero(rms >= max(.002, np.quantile(rms, .95) * .06))
    if active.size < 8:
        return None
    start, stop = int(active[0]), int(active[-1]) + 1
    db = 20 * np.log10(rms[active])
    gaps = np.diff(active) - 1
    pause = int(gaps.max(initial=0)) * 20
    # Normalised correlation needs overlap energies for both windows at each lag.
    # Sample up to 180 active windows, independently of maximum STT utterance length.
    offsets = active[active < len(blocks)-1]
    if offsets.size > 180:
        offsets = offsets[np.linspace(0, offsets.size-1, 180, dtype=int)]
    frames = np.lib.stride_tricks.sliding_window_view(pcm, 2*HOP)[offsets*HOP]
    frames -= frames.mean(axis=1, keepdims=True)
    spectrum = np.fft.rfft(frames, n=1024)
    corr = np.fft.irfft(np.abs(spectrum)**2, n=1024)[:, :251]
    energy = np.pad(np.cumsum(frames*frames, axis=1), ((0, 0), (1, 0)))
    scale = energy[:, -1:] - energy[:, :251]
    corr /= np.sqrt(np.maximum(1.e-12, scale * energy[:, :-252:-1]))
    peaks = (corr[:, 1:-1] > corr[:, :-2]) & (corr[:, 1:-1] >= corr[:, 2:])
    peaks[:, :34] = False
    # Prefer the earliest strong harmonic match to avoid octave jumps.
    valid = peaks & (corr[:, 1:-1] >= np.maximum(.56, .91 * np.max(corr[:, 35:250], axis=1, keepdims=True)))
    voiced = valid.any(axis=1)
    if voiced.sum() < max(5, len(voiced)*.20):
        return None
    lags = valid[voiced].argmax(axis=1) + 1
    pitches = RATE / lags
    pitch = float(np.median(pitches))
    semitones = 12 * np.log2(pitches / pitch)
    width = max(2, len(pitches)//4)
    delta = np.median(semitones[-width:]) - np.median(semitones[:width])
    trend = 'rising' if delta > 2 else 'falling' if delta < -2 else 'level'
    span = np.ptp(np.quantile(semitones, [.1, .9]))
    # Bursts and unvoiced tails can also be consonants. Never label laughter or intent.
    pulsed = bool(np.count_nonzero((gaps >= 3) & (gaps <= 10)) >= 2 and (stop-start) <= 75)
    tail = offsets >= stop-10
    airy = bool(tail.sum() >= 6 and not voiced[tail].any() and np.median(rms[offsets[tail]]) < np.median(rms[active]))
    return Features(float(np.sqrt(np.mean(pcm**2))), float(np.median(db)), pitch, float(span), trend,
                    (stop-start)/50, pause, bool(np.quantile(db, .95) - np.median(db) > 9), pulsed, airy,
                    float(voiced.mean()))


def relative(value, threshold, labels):
    return labels[0] if value < -threshold else labels[2] if value > threshold else labels[1]


class Baseline:
    """Session-only rolling medians. Compare before adding the current utterance."""
    def __init__(self):
        self.history = deque(maxlen=20)

    def observe(self, features, text):
        # Fragmentary voicing is too weak to compare pitch or update the reference speaker.
        if features.voiced_fraction < .35 or features.speech_seconds < .35:
            return ''
        japanese = re.findall(r'[ぁ-ヿ一-龯々]', text)
        units = len(japanese) or len(re.findall(r"[a-zA-Z]+(?:'[a-z]+)?", text))
        rate = units / features.speech_seconds
        lang = 'ja' if japanese else 'en'
        cues = ['contour=' + features.contour]
        if features.pause_ms >= 200:
            cues.append(f'internal_pause_ms={features.pause_ms}')
        if features.span_st > 6:
            cues.append('wide_pitch_range')
        if features.emphasis:
            cues.append('energy_peaks')
        if features.pulsed:
            cues.append('short_separated_bursts')
        if features.airy_tail:
            cues.append('unvoiced_quiet_tail')
        if len(self.history) >= 3:
            pitch = median(p[0] for p in self.history)
            level = median(p[1] for p in self.history)
            cues.append('relative_pitch=' + relative(12*math.log2(features.pitch/pitch), 2., ('low','usual','high')))
            cues.append('relative_energy=' + relative(features.dbfs-level, 4., ('soft','usual','loud')))
            rates = [p[2] for p in self.history if p[3] == lang]
            if len(rates) >= 3 and units >= 2:
                cues.append('relative_text_rate=' + relative(rate / median(rates)-1, .23, ('slow','usual','fast')))
        if features.speech_seconds >= .6 and units >= 2 and features.pause_ms < 900:
            self.history.append((features.pitch, features.dbfs, rate, lang))
        return ', '.join(cues)


class Analyzer:
    """At most one in flight. A tardy worker cannot update the next turn or block shutdown."""
    def __init__(self):
        self.available = threading.BoundedSemaphore(1)

    def start(self, data):
        if not self.available.acquire(blocking=False):
            return None
        job = Future()
        start = time.monotonic()

        def work():
            try:
                result = analyze(data)
                job.set_result((result, round(1000*(time.monotonic()-start), 2)))
            except Exception:
                job.set_result((None, None))
            finally:
                self.available.release()

        try:
            threading.Thread(target=work, daemon=True, name='ray-host-acoustics').start()
        except RuntimeError:
            self.available.release()
            return None
        return job

    @staticmethod
    def collect(job):
        if job is None:
            return None, {'status':'busy'}
        if not job.done():
            return None, {'status':'late'}
        features, ms = job.result()
        if features is not None and (features.voiced_fraction < .35 or features.speech_seconds < .35):
            features = None
        return features, dict(status='ready' if features else 'failed' if ms is None else 'uncertain', ms=ms)

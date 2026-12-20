"""Irodori用の48 kHzモノラル処理。専用ワーカーの中だけでロードする。"""
from functools import lru_cache

import numpy as np
from scipy import fft, ndimage, signal

from ravora.irodori_voice import studio_pitch

RATE = 48000
MS = RATE // 1000
# 48 kHz、BS.1770 K特性。400 msの窓を100 msずつ進める。
_K = np.array([
    [1.53512485958697, -2.69169618940638, 1.19839281085285,
     1., -1.69065929318241, .73248077421585],
    [1., -2., 1., 1., -1.99004745483398, .99007225036621],
])


def loudness(x):
    """モノラルの積分ラウドネス。400 ms未満はある部分だけで近似する。"""
    hop = MS * 100
    y = signal.sosfilt(_K, x)
    if len(y) < 4 * hop:
        return -.691 + 10 * np.log10(max(1e-9, np.mean(y * y)))
    blocks = y[:len(y) // hop * hop].reshape(-1, hop)
    power = np.convolve(np.mean(blocks * blocks, axis=1), np.ones(4) / 4, 'valid')
    power = power[power > 10 ** ((-70 + .691) / 10)]
    if not power.size:
        raise ValueError('IRODORI_NO_SIGNAL')
    return -.691 + 10 * np.log10(np.mean(power[power > .1 * np.mean(power)]))


def _bell(hz, q, db):
    gain = 10 ** (db / 40)
    angle = 2 * np.pi * hz / RATE
    a = np.sin(angle) / (2 * q)
    b = -2 * np.cos(angle)
    return np.array([1 + a*gain, b, 1 - a*gain, 1 + a/gain, b, 1 - a/gain]) / (1 + a/gain)


def _smooth(x):
    x = np.clip(x, 0, 1)
    return x*x*(3-2*x)


@lru_cache(maxsize=1)
def _filters():
    high = signal.butter(3, 92, btype='highpass', fs=RATE, output='sos')
    low = signal.butter(6, 6000, btype='lowpass', fs=RATE, output='sos')
    eq = np.array([_bell(*params) for params in (
        (630, .92, 1.94), (1390, 1.26, -.42), (2800, 1.16, .84),
        (4400, 1.15, .4), (7800, .94, 1.0))])
    hz = fft.rfftfreq(1024, 1/16000)
    bins = np.flatnonzero((hz > 1550) & (hz < 5350)).astype(np.int32)
    band = _smooth((hz[bins]-1550)/680) * _smooth((5350-hz[bins])/1260)
    return high, low, eq, signal.windows.hann(640, sym=False).astype('f'), bins, band.astype('f')


def _raise_pitch(x, semitones, low):
    import parselmouth as pm
    from parselmouth.praat import call

    sound = pm.Sound(x, sampling_frequency=RATE)
    obj = call(sound, 'To Manipulation', .005, 90, 685)
    pitch = call(obj, 'Extract pitch tier')
    if call(pitch, 'Get number of points') < 5:
        # 息や無声子音だけの先頭も破棄しない。
        return x
    call(pitch, 'Multiply frequencies', sound.xmin, sound.xmax, 2 ** (semitones/12))
    call([pitch, obj], 'Replace pitch tier')
    delta = call(obj, 'Get resynthesis (overlap-add)').values[0].copy() - x
    return x + signal.sosfiltfilt(low, delta)


def _harmonics(y, window, bins, band):
    """補正量だけを16 kHzで計算。原音の息や子音の高域を残す。"""
    x = signal.resample_poly(y.astype('f'), 1, 3, window=('kaiser', 7.8))
    frames = np.lib.stride_tricks.sliding_window_view(np.pad(x, (320, 479)), 640)[::160]
    z = fft.rfft(frames * window, 1024, axis=1)
    power = z.real**2 + z.imag**2
    # パワースペクトルから周期性を得る。無声部のノイズは持ち上げない。
    ac = fft.irfft(power, 1024, axis=1)[:, :120]
    period = ac[:, 24:].max(1) / (ac[:, 0] + 1e-10)
    voiced = _smooth((period - .5) / .30)
    energy = ndimage.gaussian_filter1d(power[:, :360], 1.35, axis=1, truncate=3.)
    center = energy[:, bins]
    sides = .5 * (energy[:, bins-7] + energy[:, bins+7])
    contrast = _smooth((10*np.log10((center+1e-12)/(sides+1e-12)) - 1.5) / 8)
    relative = _smooth((10*np.log10((center+1e-12)/(energy.max(1, keepdims=True)+1e-12)) + 43) / 14)
    weight = ndimage.gaussian_filter1d(band * contrast * relative * voiced[:, None], .75, axis=1)
    delta = np.zeros_like(z)
    delta[:, bins] = z[:, bins] * np.expm1((1.9*np.log(10.)/20.) * weight)
    parts = fft.irfft(delta, 1024, axis=1)[:, :640] * window
    out = np.zeros(160*(len(parts)+3), dtype='f')
    # Hann窓の75%重複。二乗和は1.5。
    for i in range(4):
        data = parts[i::4].reshape(-1)
        out[i*160:i*160+len(data)] += data
    change = out[320:320+len(x)] / 1.5
    return y + signal.resample_poly(change, 3, 1, window=('kaiser', 7.8))[:len(y)]


def shape(raw, acting):
    """長さを変えずに声の高さ、EQ、倍音を調整する。"""
    x = np.asarray(raw, dtype=np.float64)
    if x.ndim != 1 or not RATE//10 <= len(x) <= RATE*30 or not np.isfinite(x).all():
        raise ValueError('INVALID_IRODORI_WAVE')
    high, low, eq, window, bins, band = _filters()
    semitones = studio_pitch(acting)
    if semitones:
        x = _raise_pitch(x, semitones, low)
    y = signal.sosfilt(eq, signal.sosfiltfilt(high, x))
    return _harmonics(y, window, bins, band)


def leading_cut(raw):
    """先頭の弱い発音を含め、立ち上がりより70 ms前から残す。"""
    frame = MS*10
    head = raw[:min(60, len(raw)//frame)*frame].reshape(-1, frame)
    active = np.flatnonzero(np.mean(head**2, axis=1) > 10**(-54/10))
    return frame * min(20, max(0, int(active[0])-7)) if len(active) else 0


def _blend(previous, wave, sent):
    """高さ補正の端の位相差を、まだ送っていない300 msの中で吸収する。"""
    width = 24 * MS
    start = sent + 2 * MS
    end = len(previous) - 52 * MS

    def energy(x):
        sums = np.cumsum(np.r_[0., x*x])
        return (sums[width::MS] - sums[:-width:MS]) / width

    a, b = previous[start:end], wave[start:end]
    cost = energy(a-b) / (energy(a) + energy(b) + 1.e-5)
    idx = int(np.argmin(cost))
    at = start + idx * MS
    offset = 0
    left = previous[at:at+width]
    if cost[idx] > .025:
        # 母音が続くときは約1周期の範囲で位相を合わせる。
        margin = 4 * MS
        around = wave[at-margin:at+width+margin]
        cross = np.correlate(around, left, mode='valid')
        sums = np.cumsum(np.r_[0., around**2])
        power = sums[width:] - sums[:-width] + np.sum(left**2)
        offset = int(np.argmax((2*cross+1e-15)/(power+1e-15))) - margin
    right = wave[at+offset:at+width+offset]
    fade = .5 - .5*np.cos(np.linspace(0, np.pi, width))
    mixed = wave.copy()
    mixed[:at] = previous[:at]
    mixed[at:at+width] = left*(1-fade) + right*fade
    if offset:
        # 無音に近い地点へ戻す。端を切り捨てず、発話の長さも保つ。
        after = at + width
        gaps = energy(wave[after+margin:len(wave)-margin])
        restore = after + margin + int(np.argmin(gaps))*MS
        mixed[after:restore] = wave[after+offset:restore+offset]
        mixed[restore:restore+width] = (wave[restore+offset:restore+width+offset]*(1-fade)
                                        + wave[restore:restore+width]*fade)
    return mixed, (at, offset)


class StudioAudio:
    """一区切りで一つ作る。累積の生波形から今回新しく確定した部分だけを返す。"""

    def __init__(self, acting):
        self.acting = acting
        self.cut = None
        self.joins = []
        self._sent = 0
        self._previous = None
        self._finished = False

    def push(self, raw, *, final):
        raw = np.asarray(raw)
        if (self._finished or raw.ndim != 1 or len(raw) % 2
                or (not final and len(raw) < 600*MS)
                or not np.isfinite(raw).all()):
            raise ValueError('INVALID_IRODORI_CHUNK')
        if self.cut is None:
            self.cut = leading_cut(raw)
        prev = self._previous
        if prev is not None and len(raw)-self.cut <= len(prev):
            raise ValueError('INVALID_IRODORI_ORDER')
        x = shape(raw[self.cut:], self.acting)
        peak = np.max(np.abs(x))
        if not np.isfinite(peak) or (final and peak < .01):
            raise ValueError('IRODORI_NO_SIGNAL')
        # 先頭の弱い子音や息で音量を決定しない。後続は全体の測定値へ徐々に戻す。
        ceiling = .82 / max(peak, 1.e-9)
        steady = min(10**(-5.5/20), ceiling)
        y = x * steady
        if final:
            gain = min(10**((-20-round(loudness(x), 1))/20), ceiling)
            if prev is None:
                y = x * gain
            else:
                begin = len(prev)
                end = min(len(x), begin + 300*MS)
                y[begin:end] *= 1 + (gain/steady - 1)*_smooth(np.linspace(0, 1, end-begin))
                y[end:] = x[end:] * gain
        if prev is not None:
            y, splice = _blend(prev, y, self._sent)
            self.joins.append(splice)
        stop = len(y) if final else len(y) - 300*MS
        if stop <= self._sent:
            raise ValueError('INVALID_IRODORI_ORDER')
        # 確定した部分だけを取り出す。フィルターの前後に本物の波形を使う。
        half = signal.resample_poly(y, 1, 2, window=('kaiser', 11.5))
        out = half[self._sent//2:stop//2]
        if not np.isfinite(out).all() or np.max(np.abs(out)) >= .999:
            raise ValueError('INVALID_IRODORI_LEVEL')
        pcm = np.rint(out * 32768).astype('<i2').tobytes()
        native = y[self._sent:stop]
        self._previous = y if not final else None
        self._sent = stop
        self._finished = final
        return pcm, native

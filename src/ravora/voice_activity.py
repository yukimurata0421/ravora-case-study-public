"""日本語の言い直しを終話前に拾う補助判定。音声も推論状態も入力間で共有しない。"""
from collections import deque
from functools import lru_cache
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path


# local-stt が同梱する16 kHz版。自動ダウンロードやGPUの追加割当はしない。
MODEL_SHA256 = '4cbf549b8326f60f80f2536d9eefeb450a9abe83365a098031c89719f1be17d2'


@lru_cache(maxsize=1)
def speech_model():
    try:
        package = find_spec('faster_whisper')
        if not package or not package.origin:
            return None
        data = (Path(package.origin).parent/'assets/silero_vad_v6.onnx').read_bytes()
        if sha256(data).hexdigest() != MODEL_SHA256:
            return None
        import numpy as np
        import onnxruntime as ort
        options = ort.SessionOptions()
        options.intra_op_num_threads = options.inter_op_num_threads = 1
        options.add_session_config_entry('session.intra_op.allow_spinning', '0')
        return np, ort.InferenceSession(data, options, providers=['CPUExecutionProvider'])
    except Exception:
        # An optional wheel may be absent, incompatible or missing a native library.
        return None


class QuietSpeech:
    def __init__(self):
        self.model = speech_model()
        self.power = deque(maxlen=35)
        self.floor = None
        self.probability = 0.
        self.possible_ms = None
        self.split = False
        self.speech_ms = 0.
        self.words = False
        self.burst_start = self.burst_last = None
        self.ignored_bursts = 0
        self.attack_power = None
        self.burst_limit = 80
        self.added_ms = 0.
        if self.model:
            np, _ = self.model
            self.h = np.zeros((1, 1, 128), 'f')
            self.c = self.h.copy()
            self.previous = np.zeros(64, 'f')
            self.pending = np.empty(0, 'f')

    def _infer(self, block):
        np, session = self.model
        self.pending = np.concatenate((self.pending, np.asarray(block, dtype='f')/32768))
        if len(self.pending) < 512:
            return
        frame, self.pending = self.pending[:512], self.pending[512:]
        gain = min(20., .07/max(.0001, float(np.sqrt(np.mean(frame**2)))))
        frame = frame*max(1., gain)
        samples = np.clip(np.concatenate((self.previous, frame)), -1, 1).reshape(1, -1)
        score, self.h, self.c = session.run(None, {'input': samples, 'h': self.h, 'c': self.c})
        self.previous = frame[-64:]
        self.probability = float(score.reshape(-1)[-1])

    def _check_burst(self, block, quiet_ms, end_ms, loud, energy):
        """長い発話の間の短い打音だけを保留する。認識用PCMはそのまま残す。"""
        # 小さい立ち上がりの直後に大きい打音が来ると、先頭10msだけで仮案を失う。
        # 次の窓で電力が12dB以上跳ね、交差数が多い場合に限って打音扱いにする。
        probe = self.attack_power
        self.attack_power = None
        if self.burst_start is None and loud and self.model and self.probability < .20 and end_ms >= 8000:
            changes = sum((a < 0) != (b < 0) for a, b in zip(block, block[1:]))
            attack = probe is not None and energy >= probe * 16 and changes >= .25*len(block)
            if len(block) >= 80 and quiet_ms >= 200 and (attack or changes >= .16*len(block)):
                self.burst_limit = 120 if attack else 80
                self.burst_start = end_ms - len(block)/16
                self.burst_last = end_ms
            elif (probe is None and quiet_ms >= 350 and self.probability < .12
                  and not self.split and 0 < energy < (32768*.015)**2):
                self.attack_power = energy
                return False
        if probe is not None and self.burst_start is None:
            return True
        if self.burst_start is None:
            return loud
        # 母音・継続音・近接した二音目・検出器故障のいずれでも再発声側に倒す。
        if (not self.model or self.probability >= .35 or
                (loud and (end_ms-self.burst_start >= self.burst_limit or end_ms-self.burst_last > 30))):
            self.burst_start = self.burst_last = None
            self.possible_ms = None
            return True
        if loud:
            self.burst_last = end_ms
        elif end_ms-self.burst_last >= 120:
            self.burst_start = self.burst_last = None
            self.possible_ms = None
            self.ignored_bursts += 1
        return False

    def observe(self, block, power, quiet_ms, end_ms, loud):
        if self.model:
            try:
                self._infer(block)
            except Exception:
                self.model = None
                self.possible_ms = None
                self.probability = 0.
        if self.model and quiet_ms > 250 and self.power and not self.split:
            # 背景の中央値より3 dB以上、かつ−55 dBFS以上の音だけを再判定する。
            self.floor = max((32768*10**(-55/20))**2, sorted(self.power)[len(self.power)//2]*2)
        energy = power/len(block)
        if not self.split:
            self.power.append(energy)
        if self.model and self.floor and energy >= self.floor:
            if self.probability >= .35:
                if not loud:
                    self.added_ms += len(block)/16
                loud = True
                self.possible_ms = None
            elif self.possible_ms is None and quiet_ms < (1050 if self.split else 850):
                self.possible_ms = end_ms
        loud = self._check_burst(block, quiet_ms, end_ms, loud, energy)
        if self.split and loud:
            # White noise can trip the original loudness gate. Keep the raw audio
            # but require speech evidence before rejecting a no-text continuation.
            crossings = sum((a < 0) != (b < 0) for a, b in zip(block, block[1:]))
            if self.probability >= .35 or crossings < .35*len(block):
                self.speech_ms += len(block)/16
        return loud

    def waiting(self, end_ms):
        return self.attack_power is not None or self.burst_start is not None or (
            self.possible_ms is not None and end_ms - self.possible_ms < 225)

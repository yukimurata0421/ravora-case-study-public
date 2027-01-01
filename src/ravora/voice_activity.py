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


# この間隔以内に続く打音は、判定を分けず同じ一続きの音として調べる。
SAME_BURST_MS = 30


class _LowRumble:
    """本人マイクの終話用。認識・録音用のPCMにはフィルターをかけない。"""

    def __init__(self, np):
        self.np = np
        self.blocks = deque(maxlen=8)
        self.window = np.hanning(8 * 160)
        self.end_ms = None

    def observe(self, block, end_ms, energy, loud):
        # 16 kHz、連続した10ms窓だけを使う。欠落や不定長の入力は保護する。
        if self.end_ms != end_ms - 10 or len(block) != 160:
            self.blocks.clear()
        self.end_ms = end_ms
        if len(block) != 160:
            return False
        np = self.np
        self.blocks.append(np.array(block, dtype='f'))
        if not loud or len(self.blocks) < self.blocks.maxlen or energy >= (32768 * .016)**2:
            return False
        # 窓関数の端で再発声を見落とさないよう、最新10msで急に大きくなる音、
        # 変化の速い子音や打音は残す。
        samples = np.concatenate(self.blocks)
        if energy >= 2 * np.mean(samples**2) or np.mean(np.diff(self.blocks[-1])**2) >= .04 * energy:
            return False
        # 80ms窓の周波数間隔は12.5 Hz。電力の9割以上が0〜62.5 Hzにある時だけ。
        spectrum = abs(np.fft.rfft(samples * self.window))**2
        return spectrum[:6].sum() > .90 * spectrum.sum()


class QuietSpeech:
    _VERIFY_MS = 225
    _FRAME_MS = 512 / 16

    def __init__(self, *, owner=False):
        self.model = speech_model()
        self.rumble = _LowRumble(self.model[0]) if owner and self.model else None
        self.ignored_rumble_ms = 0
        self.power = deque(maxlen=35)
        self.floor = None
        self.probability = 0.
        self.vad_through_ms = 0
        self.last_possible_voice_ms = 0
        self.last_speech_evidence_ms = 0
        self._above_since = self._loud_since = self._loud_end = None
        self.possible_ms = None
        self.split = False
        self.speech_ms = 0.
        self.words = False
        self.burst_start = self.burst_last = None
        self.last_impulse_ms = None
        self.ignored_bursts = 0
        self.attack_power = None
        self.burst_limit = 80
        self.added_ms = 0.
        self.decay_guard = False
        self._strong_ms = None
        self._falling = False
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
                (loud and (end_ms-self.burst_start >= self.burst_limit or end_ms-self.burst_last > SAME_BURST_MS))):
            self.burst_start = self.burst_last = None
            self.possible_ms = None
            return True
        if loud:
            # 同じ入力チャンクの中で打音の扱いが決まっても、復号の範囲を照合できるようにする。
            self.last_impulse_ms = self.burst_last = end_ms
        elif end_ms-self.burst_last >= 120:
            self.burst_start = self.burst_last = None
            self.possible_ms = None
            self.ignored_bursts += 1
        return False

    def _track_tail(self, end_ms, duration, loud):
        # 短い物音で先行案を失わないための判断にだけ使う。音声区間は削らない。
        if self.probability < .20:
            self._above_since = None
        elif self._above_since is None:
            self._above_since = end_ms - duration
        if loud:
            if self._loud_end is None or end_ms - self._loud_end > SAME_BURST_MS:
                self._loud_since = end_ms - duration
            self._loud_end = end_ms
        sustained = self._above_since is not None and end_ms - self._above_since >= 160
        # 既に声と判定した区間の直後には、静かなフレームにもVADの値が残る。
        # 連続した弱い残りだけを区別する。新たな立ち上がりや強い反応は保護する。
        trailing = (sustained and not loud and self._loud_end is not None
                    and self._above_since <= self._loud_end - 160
                    and end_ms - self._loud_end < 160)
        if (self.probability >= .50 or (loud and self.probability >= .35)
                or (sustained and not trailing)
                or (loud and end_ms - self._loud_since > 120)):
            self.last_speech_evidence_ms = end_ms

    def ambiguous_after(self, boundary):
        """短い音を調査中。これだけで前の案の採用・再生は許可しない。"""
        return bool(self.model and not self.split and self.vad_through_ms > boundary
                    and self.last_speech_evidence_ms <= boundary)

    def observe(self, block, power, quiet_ms, end_ms, loud):
        previous = self.probability
        if self.model:
            try:
                self._infer(block)
                self.vad_through_ms = end_ms
                if self.probability >= .20:
                    self.last_possible_voice_ms = end_ms
            except Exception:
                self.model = None
                self.possible_ms = None
                self.probability = 0.
        if self.model and quiet_ms > 250 and self.power and not self.split:
            # 背景の中央値より3 dB以上、かつ−55 dBFS以上の音だけを再判定する。
            self.floor = max((32768*10**(-55/20))**2, sorted(self.power)[len(self.power)//2]*2)
        energy = power/len(block)
        fading = False
        if self.decay_guard and self.model and not self.split:
            # 大きな声の直後にVADの残りだけで背景音を発声末に加算しない。
            # 小声から始まる入力、再上昇、背景から離れた音、PCM本体は従来どおり。
            if loud and self.probability >= .75:
                self._strong_ms = end_ms
                self._falling = True
            elif self.probability > previous + .04 or self.probability < .20:
                self._falling = False
            fading = bool(self._falling and self._strong_ms is not None
                          and 80 <= end_ms - self._strong_ms <= 600
                          and self.floor and energy < min(self.floor * 2, (32768 * 10**(-48/20))**2))
        if not self.split:
            self.power.append(energy)
        # VADが発声の可能性を示す間は従来どおり。低い連続音だけなら
        # 物音の保留・再発声・終話の各判定で同じ窓を静音として扱う。
        if (self.model and self.rumble and not self.split and self.probability < .20
                and self.rumble.observe(block, end_ms, energy, loud)):
            loud = False
            self.ignored_rumble_ms += 10
        elif self.model and self.floor and energy >= self.floor and not fading:
            if self.probability >= .35:
                if not loud:
                    self.added_ms += len(block)/16
                loud = True
                self.possible_ms = None
            elif self.possible_ms is None and quiet_ms < (1050 if self.split else 850):
                self.possible_ms = end_ms
        self._track_tail(end_ms, len(block)/16, loud)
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
            self.possible_ms is not None and end_ms - self.possible_ms < self._VERIFY_MS)

    def snapshot_waiting(self, end_ms):
        # 弱い音を検出した後だけ、仮の全文を出す前に検出器の1フレーム分を追加する。
        # 既に確定した入力の待ち時間、終話の条件、短窓の表示は変えない。
        return self.waiting(end_ms) or (
            self.model is not None and self.possible_ms is not None
            and end_ms - self.possible_ms < self._VERIFY_MS + self._FRAME_MS)

    def quiet_after_probe(self, end_ms, through):
        """弱音の後も声が続いていないか実際に処理したVADフレームで確認する。"""
        return bool(self.model and not self.split and self.possible_ms is not None
                    and self.possible_ms <= through and self.vad_through_ms >= self.possible_ms + 128
                    and self.vad_through_ms >= end_ms - self._FRAME_MS
                    and self.probability < .05 and self.last_speech_evidence_ms <= through
                    and self.attack_power is None and self.burst_start is None
                    and (self.last_impulse_ms or 0) <= through and len(self.power) >= 12
                    and max(list(self.power)[-12:]) < (32768 * 10**(-48/20))**2)

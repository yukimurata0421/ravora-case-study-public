"""共演の音声だけを対象にした日本語の表出推定。入力と推論結果はメモリ内に限る。"""
from dataclasses import dataclass
from hashlib import sha256
import io
from pathlib import Path

import numpy as np


ROOT = Path.cwd() / 'assets' / 'ser'
ENCODER_SHA = '1510041dce24a2e9e84ec546807ac408ae496da6d1ed41bc3ccba649623f8e19'
HEAD_SHA = '57fa6a8b4ca60fb92c75fbb930e9010c10bd5369bd3de873b7f07d6455a247a3'
TINY_HEAD_SHA = '952a75f0ede6afeb44b9ab8b5d3612255d58e468bd40a957cb897f03c399a93a'
ONSET_HEAD_SHA = 'b8812ff1f4fc590a5be7dd1a4745cef1139066521f3bf47c153db7cfc5a2c613'
PRETRAINED_HEAD_SHA = 'c4da51ff0b666621aa11deea7415683af185af37201f5e9514a1d4330cb19527'
PRETRAINED_MINIMUM = .86
TINY_FILES = {
    'model.bin': (75538270, 'dcb76c6586fc06cbdac6dd21f14cfd129cc4cdd9dce19bf4ffa62e59cbe6e6d1'),
    'config.json': (2249, 'a73a28cdfe1c43ccc7202fa333d1f89c202477271407ae9a7f19afa52039cac8'),
    'vocabulary.txt': (459861, '34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913'),
}
CLASSES = ('anger', 'disgust', 'fear', 'happy', 'sad', 'surprise', 'read')
RATE = 16000


def owner_files(root):
    """本人用にはCPUで完結するYAMNetと対になる分類器だけを渡す。"""
    files = {}
    for name, limit, expected in (('yamnet.onnx', 17_000_000, ENCODER_SHA),
                                  ('ja-v1.npz', 120_000, HEAD_SHA)):
        path = root / name
        if (not path.is_file() or path.resolve(strict=True) != path
                or path.stat().st_size > limit):
            return {}
        data = path.read_bytes()
        if sha256(data).hexdigest() != expected:
            return {}
        files[name] = data
    return files


def encoder(path):
    """検証済みの単一ファイルのみ。外部プロバイダやGPUは使わない。"""
    if path.stat().st_size > 17_000_000:
        raise ValueError('INVALID_SER_ENCODER')
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != ENCODER_SHA:
        raise ValueError('INVALID_SER_ENCODER')
    import onnxruntime as ort
    opts = ort.SessionOptions()
    opts.inter_op_num_threads = opts.intra_op_num_threads = 1
    opts.add_session_config_entry('session.intra_op.allow_spinning', '0')
    return ort.InferenceSession(raw, opts, providers=['CPUExecutionProvider'])


def encode(session, pcm):
    """YAMNetの発声イベントと埋め込みを集約する。学習と実行で同じ処理を使う。"""
    if pcm.ndim != 1 or pcm.size < RATE * .6 or not np.isfinite(pcm).all():
        raise ValueError('INVALID_SER_AUDIO')
    # マイク終端の無音や合成音声の後置パディングを学習対象から除く。
    blocks = pcm[:len(pcm)//320*320].reshape(-1, 320)
    levels = np.sqrt(np.mean(blocks*blocks, axis=1))
    indices = np.flatnonzero(levels >= max(.002, float(np.quantile(levels, .95)) * .06))
    if len(indices) < 20:
        raise ValueError('WEAK_SER_AUDIO')
    pcm = pcm[indices[0]*320:(indices[-1]+1)*320]
    if len(pcm) > RATE*8:
        pcm = np.concatenate((pcm[:4*RATE], pcm[-4*RATE:]))
    scores, embedded = session.run(['output_0', 'output_1'], {'waveform': pcm.astype(np.float32, copy=False)})
    if (scores.ndim != 2 or scores.shape[1] != 521 or not len(scores)
            or embedded.shape != (len(scores), 1024)
            or not (np.isfinite(scores).all() and np.isfinite(embedded).all())):
        raise ValueError('INVALID_SER_OUTPUT')
    return embedded.mean(axis=0), embedded.std(axis=0), scores.max(axis=0)


def unit(x):
    return x / np.maximum(np.linalg.norm(x, axis=-1, keepdims=True), 1.e-8)


def vector(mean, spread, peaks):
    return np.concatenate((unit(mean), unit(spread), unit(peaks[..., :45])), axis=-1)


class TinyEncoder:
    """音声エンコーダだけを利用。デコード・テキスト生成・自動ダウンロードはしない。"""
    def __init__(self, directory):
        files = {}
        for name, (size, digest) in TINY_FILES.items():
            path = directory / name
            if path.stat().st_size != size:
                raise ValueError('INVALID_TINY_ENCODER')
            files[name] = path.read_bytes()
            if sha256(files[name]).hexdigest() != digest:
                raise ValueError('INVALID_TINY_ENCODER')
        import ctranslate2
        from faster_whisper.feature_extractor import FeatureExtractor
        self.mel = FeatureExtractor()
        self.model = ctranslate2.models.Whisper('local', files=files, device='cpu', compute_type='int8',
                                                intra_threads=1, inter_threads=1)

    def features(self, pcm, *, onset=False):
        import ctranslate2
        if pcm.ndim != 1 or len(pcm) < .6 * RATE or not np.isfinite(pcm).all():
            raise ValueError('INVALID_SER_AUDIO')
        # 上限5秒。長い発話では冒頭と語尾を同じ長さだけ使う。
        half = 5 * RATE // 2
        if len(pcm) > 2 * half:
            pcm = np.concatenate((pcm[:half], pcm[-half:]))
        mel = np.ascontiguousarray(self.mel(pcm)[None, :, :])
        frames = np.asarray(self.model.encode(ctranslate2.StorageView.from_array(mel)))[0]
        if frames.ndim != 2 or frames.shape[1] != 384 or len(frames) < 2 or not np.isfinite(frames).all():
            raise ValueError('INVALID_SER_OUTPUT')
        parts = [frames.mean(0), frames.std(0), np.diff(frames, axis=0).std(0)]
        if onset:
            # 同じ推論の20ms刻みの出力を再利用。無音の長さは表出分類に使わない。
            parts.append(opening_spread(pcm, frames))
        return np.concatenate(parts)


def opening_spread(pcm, frames):
    """冒頭の持続音から400ms。単発の打音では窓を開始しない。"""
    blocks = pcm[:len(pcm)//320*320].reshape(-1, 320)
    rms = np.sqrt(np.mean(blocks*blocks, axis=1))
    active = rms >= max(.002, .12*np.quantile(rms, .95))
    core = np.flatnonzero(np.convolve(active.astype(int), np.ones(5), mode='valid') >= 3)
    offset = int(core[0]) if len(core) else 0
    initial = frames[offset:offset+20]
    if len(initial) < 6:
        initial = frames[:20]
    return initial.std(0)


def tiny_vector(features):
    parts = [unit(part) for part in np.split(features[..., :1152], 3, axis=-1)]
    if features.shape[-1] == 1536:
        parts.append(.25 * unit(features[..., 1152:]))
    return np.concatenate(parts, axis=-1)


@dataclass(frozen=True, repr=False)
class Head:
    beta: np.ndarray
    bias: np.ndarray
    centers: np.ndarray
    temperature: float
    minimum: float = .80

    @classmethod
    def load(cls, path, *, tiny=False, onset=False, pretrained=False):
        if path.stat().st_size > 120_000:
            raise ValueError('INVALID_SER_HEAD')
        raw = path.read_bytes()
        if pretrained:
            expected, minimum = PRETRAINED_HEAD_SHA, PRETRAINED_MINIMUM
        elif onset:
            expected, minimum = ONSET_HEAD_SHA, .825
        else:
            expected, minimum = (TINY_HEAD_SHA if tiny else HEAD_SHA), .80
        if sha256(raw).hexdigest() != expected:
            raise ValueError('INVALID_SER_HEAD')
        with np.load(io.BytesIO(raw), allow_pickle=False) as data:
            scale = 10. if tiny or onset or pretrained else float(data['temperature'])
            return cls(data['beta'], data['bias'], data['centers'], scale, minimum)

    def predict(self, x, speech=None, *, review=None):
        # read は読み上げ用の棄却クラス。学習範囲外や曖昧な表出は「平静」にもしない。
        if speech is not None and not speech >= .4:
            return ''
        limit = .96 if speech is None else .90
        if not np.max(self.centers @ unit(x[:self.centers.shape[1]])) >= limit:
            return ''
        logits = (x @ self.beta + self.bias) * self.temperature
        weights = np.exp(logits - logits.max())
        index = int(logits.argmax())
        if index == len(CLASSES)-1:
            return ''
        if not weights[index] >= self.minimum * weights.sum():
            if review is not None:
                return review(unit(x), weights / weights.sum())
            return ''
        return CLASSES[index]


class Recognizer:
    """起動時または初回入力時に準備。欠損・破損時は同じ番組で繰り返さない。"""
    def __init__(self, root=ROOT):
        self.root = root
        self.session = self.head = None
        self.tiny = self.onset = False
        self.pretrained = False
        self.status = 'cold'

    def prepare(self):
        if self.status == 'cold':
            try:
                version = next((v for v in (4, 3, 2) if (self.root / f'ja-v{v}.npz').is_file()), 1)
                self.onset = version >= 3
                self.pretrained = version == 4
                self.tiny = version >= 2
                if self.tiny:
                    path = self.root / f'ja-v{version}.npz'
                    self.head = Head.load(path, tiny=True, onset=self.onset, pretrained=version == 4)
                    self.session = TinyEncoder(self.root / 'tiny')
                    self.session.features(np.zeros(RATE, dtype=np.float32), onset=self.onset)
                else:
                    self.head = Head.load(self.root / 'ja-v1.npz')
                    self.session = encoder(self.root / 'yamnet.onnx')
            except (FileNotFoundError, ImportError):
                self.status = 'unavailable'
            except Exception:
                self.status = 'failed'
            else:
                self.status = 'ready'
        return self.status

    def infer(self, pcm, *, review=None):
        self.prepare()
        if self.status != 'ready':
            return '', self.status
        try:
            if self.tiny:
                if len(pcm) < .65 * RATE or np.max(np.abs(pcm), initial=0.) < .004:
                    return '', 'uncertain'
                x = tiny_vector(self.session.features(pcm, onset=self.onset))
                candidate = self.head.predict(x, review=review) if self.pretrained and review else self.head.predict(x)
            else:
                mean, spread, peaks = encode(self.session, pcm)
                candidate = self.head.predict(vector(mean, spread, peaks), peaks[0])
        except ValueError as error:
            if str(error) in ('INVALID_SER_AUDIO', 'WEAK_SER_AUDIO'):
                return '', 'uncertain'
            raise
        return candidate, 'ready' if candidate else 'uncertain'

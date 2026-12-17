"""日本語共演用の表出分類器を、固定したローカルの原典から再構築・評価する。

JVNV ver.1 (Detai Xin et al., CC BY-SA 4.0)、FLEURS ja_jp (Google, CC BY 4.0)。
取得先と評価上の制約は docs/studio-operations.md を参照。
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
from itertools import islice
from pathlib import Path
import tarfile
import threading
import unicodedata
import zipfile

import av
import numpy as np

from ravora import host_ser as ser
from ravora.edge_grpc import pcm_wave
from ravora.host_acoustics import analyze


SOURCES = {
    'jvnv.zip': '6d7f5334c2288dcb92730858d8c4a8dd6e62781f02755e56e611d9844ed9bd99',
    'dev.tar.gz': '2547f19203e1272aeba99c2235326fea525d6cfb9348bafbea2c3a7929e8e441',
    'test.tar.gz': '5de465fa7aaafc4e2c13aba44771550b8cd2dd29bb9b265daeb6d92ca8e0c136',
}


def recordings(path):
    with path.open('rb') as source:
        if hashlib.file_digest(source, 'sha256').hexdigest() != SOURCES[path.name]:
            raise ValueError(f'Unexpected digest for {path.name}')
        source.seek(0)
        if path.suffix == '.zip':
            with zipfile.ZipFile(source) as corpus:
                for name in sorted(corpus.namelist()):
                    if name.endswith('.wav'):
                        _, speaker, label, _, _ = name.split('/')
                        yield speaker, label, Path(name).name, corpus.read(name)
        else:
            with tarfile.open(fileobj=source, mode='r|gz') as corpus:
                for record in corpus:
                    if record.isfile() and record.name.endswith('.wav'):
                        yield path.name.split('.')[0], 'read', record.name, corpus.extractfile(record).read()


def decode(raw):
    with av.open(io.BytesIO(raw), format='wav') as stream:
        resample = av.AudioResampler(format='s16', layout='mono', rate=ser.RATE).resample
        frames = [y for frame in stream.decode(audio=0) for y in resample(frame)] + resample(None)
        return np.concatenate([v.to_ndarray().reshape(-1) for v in frames])


def extract(session, path):
    rejected = 0
    for speaker, label, _, raw in recordings(path):
        pcm = decode(raw)
        try:
            mean, spread, peaks = ser.encode(session, pcm.astype(np.float32) / 32768)
        except ValueError as error:
            if str(error) not in ('WEAK_SER_AUDIO', 'INVALID_SER_AUDIO'):
                raise
            rejected += 1
            continue
        physical = analyze(pcm_wave(pcm.tobytes(), ser.RATE))
        good = bool(physical and physical.voiced_fraction >= .50 and physical.speech_seconds >= .65)
        yield speaker, ser.CLASSES.index(label), ser.vector(mean, spread, peaks), peaks[0], good
    print(path.name, 'rejected', rejected, flush=True)


def fit(x, y, speakers):
    # 話者を分離。読み上げ対照の開発用ファイルはアーカイブ順に分ける。
    train = np.isin(speakers, ['F1', 'M1'])
    dev = np.flatnonzero(speakers == 'dev')
    train[dev[:180]] = True
    calibration = speakers == 'F2'
    calibration[dev[180:]] = True
    x = x.astype(np.float64)
    target = np.eye(len(ser.CLASSES))[y[train]]
    center = x[train].mean(axis=0)
    a = x[train] - center
    beta = a.T @ np.linalg.solve(a @ a.T + .1 * np.eye(len(a)), target - target.mean(axis=0))
    bias = target.mean(axis=0) - center @ beta
    logits = x[calibration] @ beta + bias

    def loss(scale):
        weights = np.exp((logits - logits.max(axis=1, keepdims=True)) * scale)
        p = weights / weights.sum(axis=1, keepdims=True)
        return -np.log(p[np.arange(len(p)), y[calibration]]).mean()

    scale = min(np.arange(.5, 24.01, .25), key=loss)
    centers = np.array([ser.unit(x[train & (y == j), :2048].mean(axis=0)) for j in range(len(ser.CLASSES)-1)])
    return ser.Head(beta.astype('<f4'), bias.astype('<f4'), centers.astype('<f4'), np.float32(scale))


def cropped_reading(name, pcm):
    # 短い自発話を長い読み上げと区別して誤って怒りに分類する偏りを抑える。
    seed = int.from_bytes(hashlib.sha256(name.encode()).digest()[:8], 'big')
    rng = np.random.default_rng(seed)
    size = rng.integers(20000, 68000)
    offset = rng.integers(0, max(1, len(pcm)-size))
    return pcm[offset:offset+size]


def microphone(name, pcm):
    """入力前後の余白と異なる帯域の雑音を付加する。実録音や他の話者を混ぜない。"""
    seed = int.from_bytes(hashlib.sha256(('mic-'+name).encode()).digest()[:8], 'big')
    rng = np.random.default_rng(seed)
    level = np.sqrt(np.mean(pcm*pcm)) * 10**(-rng.uniform(10, 26)/20)
    pcm = np.pad(pcm, (320*rng.integers(0, 9), 320*rng.integers(12, 41)))
    width = int(rng.choice((1, 4, 16, 64, 128)))
    noise = np.convolve(rng.standard_normal(len(pcm)+width-1), np.ones(width)/np.sqrt(width), 'valid')
    return np.clip(pcm + level * noise, -1., 1.).astype(np.float32)


def turn_variant(name, pcm):
    """話速と音高を同時に変え、音量、反射音、前後の無音を揺らす。"""
    seed = hashlib.sha256(('turn-'+name).encode()).digest()
    rng = np.random.default_rng(int.from_bytes(seed[:8], 'big'))
    step = rng.uniform(.91, 1.09)
    x = np.interp(np.arange(0, len(pcm), step), np.arange(len(pcm)), pcm)
    # 声の前後にわずかな余裕を残し、録音先頭と末尾の余白を変える。
    levels = np.mean(x[:len(x)//320*320].reshape(-1, 320)**2, axis=1)
    active = np.flatnonzero(levels >= max(4e-6, .01*np.quantile(levels, .95)))
    if active.size and active[-1]-active[0] >= 32:
        x = x[max(0, int(active[0])-2)*320:(int(active[-1])+3)*320]
    x *= rng.uniform(.55, 1.10)
    delay = rng.integers(240, 1120)
    x[delay:] += x[:-delay] * rng.uniform(.04, .24)
    floor = np.sqrt(np.mean(x*x)) * 10**(-rng.uniform(12, 30)/20)
    width = int(rng.choice((2, 8, 32, 128)))
    x += floor * np.convolve(rng.standard_normal(len(x)+width-1), np.ones(width)/np.sqrt(width), 'valid')
    x = np.pad(x, (320*rng.integers(2, 9), 320*rng.integers(12, 41)))
    return np.clip(x, -1., 1.).astype(np.float32)


def pretraining_inputs(corpus):
    """学習対象は公開音声の3話者と日本語の開発用朗読だけ。M2とtestは評価専用。"""
    for source in ('jvnv.zip', 'dev.tar.gz'):
        for record in recordings(corpus / source):
            if record[0] in ('F1', 'M1', 'F2', 'dev'):
                yield record


def pretraining_views(speaker, name, pcm):
    yield pcm
    if speaker == 'dev':
        pcm = cropped_reading(name, pcm)
        yield pcm
    yield microphone(name, pcm)
    yield turn_variant(name, pcm)


def pretraining_features(corpus, workers=1):
    """原音と派生音の対応を維持する。音声をディスクに展開しない。"""
    worker = threading.local()

    def encode(record):
        if not hasattr(worker, 'session'):
            worker.session = ser.TinyEncoder(ser.ROOT / 'tiny')
        speaker, label, name, raw = record
        pcm = decode(raw).astype(np.float32) / 32768
        views = pretraining_views(speaker, name, pcm)
        x = [worker.session.features(v, onset=True) for v in views]
        return name, ser.CLASSES.index(label), np.stack(x)

    inputs = pretraining_inputs(corpus)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        # 未処理のWAVをコーパス全体について保持しない。
        while batch := list(islice(inputs, 8)):
            yield from pool.map(encode, batch)


def fit_pretrained(groups):
    """同じ原音の複数条件をまとめて扱い、範囲外の判定は原音だけで作る。"""
    x = ser.tiny_vector(np.concatenate([views for _, _, views in groups])).astype(np.float64)
    y = np.repeat([label for _, label, _ in groups], [len(v) for _, _, v in groups])
    ym = np.eye(len(ser.CLASSES))[y]
    xm, tm = x.mean(0), ym.mean(0)
    dx = x - xm
    # 標本数が特徴数より多いので特徴側の正規方程式を解く。
    beta = np.linalg.solve(dx.T @ dx + .03*np.eye(x.shape[1]), dx.T @ (ym-tm))
    bias = tm - xm @ beta
    clean = np.cumsum([0] + [len(v) for _, _, v in groups[:-1]])
    centers = np.stack([ser.unit(x[clean[y[clean] == i], :1152].mean(0)) for i in range(len(ser.CLASSES)-1)])
    return beta.astype('<f4'), bias.astype('<f4'), centers.astype('<f4')


def prompt_fold(text):
    """句読点、空白、全角・半角だけを変えた同文は常に同じ側に置く。"""
    key = ''.join(c for c in unicodedata.normalize('NFKC', text) if c.isalnum())
    if not key:
        raise ValueError('Missing transcript')
    return int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], 'big') % 5


def validate_unseen(groups, corpus):
    """学習対象外の話者M2を、さらに原文で5分割する。分類器の書き出しには影響しない。"""
    source = corpus / 'jvnv.zip'
    with zipfile.ZipFile(source) as archive:
        lines = archive.read('jvnv_v1/transcription.csv').decode('utf-8-sig').splitlines()
    folds = {row.split('|')[0]: prompt_fold(row.split('|')[-1]) for row in lines if row.strip()}

    def fold(name):
        return folds[Path(name).stem.split('_', 1)[1]]

    session = ser.TinyEncoder(ser.ROOT / 'tiny')
    tests = []
    for speaker, label, name, raw in recordings(source):
        if speaker != 'M2':
            continue
        pcm = decode(raw)
        features = analyze(pcm_wave(pcm.tobytes(), ser.RATE))
        x = None
        if features and features.voiced_fraction >= .50 and features.speech_seconds >= .65:
            x = ser.tiny_vector(session.features(pcm.astype(np.float32)/32768, onset=True))
        tests.append((fold(name), label, x))
    correct = wrong = 0
    for index in range(5):
        train = [g for g in groups if g[1] == ser.CLASSES.index('read') or fold(g[0]) != index]
        head = ser.Head(*fit_pretrained(train), 10., ser.PRETRAINED_MINIMUM)
        for part, label, x in tests:
            if part == index and x is not None:
                candidate = head.predict(x)
                correct += candidate == label
                wrong += bool(candidate and candidate != label)
    print('M2 clean, unseen speaker and transcript', len(tests), 'correct', correct,
          'incorrect', wrong, 'abstain', len(tests) - correct - wrong)


def train_pretrained(corpus, output, workers, check_unseen=False):
    if output.exists():
        raise FileExistsError(output)
    groups = list(pretraining_features(corpus, workers))
    print('recordings', len(groups), 'views', sum(len(v) for _, _, v in groups), flush=True)
    if check_unseen:
        validate_unseen(groups, corpus)
    beta, bias, centers = fit_pretrained(groups)
    with output.open('xb') as out:
        np.savez(out, beta=beta, bias=bias, centers=centers)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    print('sha256', digest, 'matches pinned head', digest == ser.PRETRAINED_HEAD_SHA)


def train_tiny(corpus, output, *, onset=False):
    session = ser.TinyEncoder(ser.ROOT / 'tiny')
    rows, extra, augmented = [], [], []
    for source in ('jvnv.zip', 'dev.tar.gz'):
        for i, (speaker, label, name, raw) in enumerate(recordings(corpus / source)):
            if speaker == 'dev' and i >= 180:
                break
            if speaker not in ('F1', 'M1', 'dev'):
                continue
            pcm = decode(raw).astype(np.float32) / 32768
            target = ser.CLASSES.index(label)
            rows.append((target, session.features(pcm, onset=onset)))
            if speaker == 'dev':
                pcm = cropped_reading(name, pcm)
                extra.append((target, session.features(pcm, onset=onset)))
            if onset:
                augmented.append((target, session.features(microphone(name, pcm), onset=True)))
        print(source, len(rows), len(extra), len(augmented), flush=True)
    y, data = map(np.array, zip(*(rows+extra+augmented)))
    x = ser.tiny_vector(data).astype(np.float64)
    target = np.eye(len(ser.CLASSES))[y]
    xm, ym = x.mean(0), target.mean(0)
    dx = x-xm
    beta = dx.T @ np.linalg.solve(dx @ dx.T + .03*np.eye(len(x)), target-ym)
    bias = ym-xm @ beta
    # 範囲外判定は旧版と同じ原音・全体特徴で固定する。
    original = x[:len(rows), :1152]
    centers = np.array([ser.unit(original[y[:len(rows)] == i].mean(0)) for i in range(len(ser.CLASSES)-1)])
    with output.open('xb') as out:
        np.savez(out, beta=beta.astype('<f4'), bias=bias.astype('<f4'), centers=centers.astype('<f4'))
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    print('sha256', digest, 'matches pinned head', digest == (ser.ONSET_HEAD_SHA if onset else ser.TINY_HEAD_SHA))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('corpus', type=Path, help='jvnv.zip, dev.tar.gz, test.tar.gz の置き場')
    parser.add_argument('output', type=Path, help='新規作成する検証用の .npz')
    parser.add_argument('--encoder', type=Path, default=ser.ROOT / 'yamnet.onnx')
    version = parser.add_mutually_exclusive_group()
    version.add_argument('--tiny', action='store_true', help='第2版。学習にはJVNVとFLEURS devのみ使用')
    version.add_argument('--onset', action='store_true', help='第3版。出だしの特徴と雑音・余白付き入力を追加')
    version.add_argument('--pretrain', action='store_true', help='第4版。日本語3話者と朗読から共演用分類器を事前学習')
    parser.add_argument('--workers', type=int, choices=(1, 2), default=1, help='第4版のCPU抽出並列数')
    parser.add_argument('--check-unseen', action='store_true', help='第4版の評価用話者と同じ原文を除外して5分割検証')
    args = parser.parse_args()
    if not args.pretrain and (args.check_unseen or args.workers != 1):
        parser.error('--workers and --check-unseen require --pretrain')
    if args.pretrain:
        return train_pretrained(args.corpus, args.output, args.workers, args.check_unseen)
    if args.tiny or args.onset:
        return train_tiny(args.corpus, args.output, onset=args.onset)
    session = ser.encoder(args.encoder)
    rows = [row for name in SOURCES for row in extract(session, args.corpus / name)]
    speakers, labels, x, speech, quality = map(np.array, zip(*rows))
    head = fit(x, labels, speakers)
    for group in ('F2', 'M2', 'test'):
        mask = speakers == group
        raw = (x[mask] @ head.beta + head.bias).argmax(axis=1)
        chosen = [head.predict(x[i], speech[i]) if quality[i] else '' for i in np.flatnonzero(mask)]
        matches = sum(c == ser.CLASSES[j] for c, j in zip(chosen, labels[mask]))
        print(group, 'total', len(chosen), 'raw matches', int(sum(raw == labels[mask])),
              'emitted', sum(map(bool, chosen)), 'matched', matches)
    with args.output.open('xb') as out:
        np.savez(out, beta=head.beta, bias=head.bias, centers=head.centers, temperature=head.temperature)
    digest = hashlib.sha256(args.output.read_bytes()).hexdigest()
    print('sha256', digest, 'matches pinned head', digest == ser.HEAD_SHA)


if __name__ == '__main__':
    main()

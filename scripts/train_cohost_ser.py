"""日本語共演用の表出分類器を、固定したローカルの原典から再構築・評価する。

JVNV ver.1 (Detai Xin et al., CC BY-SA 4.0)、FLEURS ja_jp (Google, CC BY 4.0)。
取得先と評価上の制約は docs/studio-operations.md を参照。
"""
import argparse
import hashlib
import io
from pathlib import Path
import tarfile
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


def train_tiny(corpus, output):
    session = ser.TinyEncoder(ser.ROOT / 'tiny')
    rows, extra = [], []
    for source in ('jvnv.zip', 'dev.tar.gz'):
        for i, (speaker, label, name, raw) in enumerate(recordings(corpus / source)):
            if speaker == 'dev' and i >= 180:
                break
            if speaker not in ('F1', 'M1', 'dev'):
                continue
            pcm = decode(raw).astype(np.float32) / 32768
            rows.append((ser.CLASSES.index(label), session.features(pcm)))
            if speaker == 'dev':
                extra.append((ser.CLASSES.index(label), session.features(cropped_reading(name, pcm))))
        print(source, len(rows), len(extra), flush=True)
    y, data = map(np.array, zip(*(rows+extra)))
    x = ser.tiny_vector(data).astype(np.float64)
    target = np.eye(len(ser.CLASSES))[y]
    xm, ym = x.mean(0), target.mean(0)
    dx = x-xm
    beta = dx.T @ np.linalg.solve(dx @ dx.T + .03*np.eye(len(x)), target-ym)
    bias = ym-xm @ beta
    centers = np.array([ser.unit(x[y == i].mean(0)) for i in range(len(ser.CLASSES)-1)])
    with output.open('xb') as out:
        np.savez(out, beta=beta.astype('<f4'), bias=bias.astype('<f4'), centers=centers.astype('<f4'))
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    print('sha256', digest, 'matches pinned head', digest == ser.TINY_HEAD_SHA)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('corpus', type=Path, help='jvnv.zip, dev.tar.gz, test.tar.gz の置き場')
    parser.add_argument('output', type=Path, help='新規作成する検証用の .npz')
    parser.add_argument('--encoder', type=Path, default=ser.ROOT / 'yamnet.onnx')
    parser.add_argument('--tiny', action='store_true', help='開発版の第2版。学習にはJVNVとFLEURS devのみ使用')
    args = parser.parse_args()
    if args.tiny:
        return train_tiny(args.corpus, args.output)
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

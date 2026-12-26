"""10分収録の共有台本。標準の録音・排他・保存を使い、以前の30項目とは別に管理する。"""
from hashlib import sha256
import json
import os
import re
import sys
import wave

import numpy as np

from record_cohost import RATE, ROOT, RequestError, exclusive, inspect, latest, menu, read_take

SCRIPT = ROOT / 'examples/cohost-ten-minutes.txt'
COLLECTION = 'ten-minute-v1'
LABELS = {'plain': '平常', 'happy': '喜び', 'annoyed': '軽い不満', 'irony': '皮肉',
          'surprise': '驚き', 'fear': '不安', 'anger': '怒り', 'sad': '悲しみ', 'disgust': '嫌悪'}


def read_script():
    items, cues = [], []
    for i, section in enumerate(SCRIPT.read_text(encoding='utf-8').split('\n## ')[1:], 1):
        heading, cue, *lines = section.strip().split('\n\n')
        match = re.fullmatch(r'(\d\d)　([^｜]+)｜(.+)', heading)
        if (not match or int(match[1]) != i or len(lines) != 10 or not cue.startswith('> レイ「')
                or any(not line.strip() or '\n' in line for line in lines)):
            raise ValueError('INVALID_RECORDING_SCRIPT')
        key = next(k for k, v in LABELS.items() if v == match[2])
        items.append((key, match[3], '\n'.join(lines), 100))
        cues.append(cue[2:])
    if len(items) != 12 or sorted(x[0] for x in items[:6]) != sorted(x[0] for x in items[6:]):
        raise ValueError('INCOMPLETE_RECORDING_SCRIPT')
    return items, cues


def windows(raw):
    """20ms窓で有音部を探す。原音は切らず、480ms以上の間を区切り候補にする。"""
    hop = RATE // 50
    signal = np.frombuffer(raw, '<i2')
    frames = signal[:len(signal)//hop*hop].reshape(-1, hop).astype('f')
    if len(frames) < 5:
        return []
    level = np.sqrt(np.mean(np.square(frames, out=frames), axis=1))
    floor, high = np.quantile(level, [.10, .95])
    threshold = max(120., high*.07, min(2*floor, high*.4))
    active = level >= threshold
    # 孤立したクリックを無視し、短い相づちを長い前後の無音に埋めない。
    indices = np.flatnonzero(active & (np.convolve(active.astype(int), np.ones(5), 'same') >= 3))
    if not len(indices):
        return []
    spans = []
    previous = 0
    for part in np.split(indices, np.flatnonzero(np.diff(indices) > 24)+1):
        if len(part) < 6:
            continue
        start, end = int(part[0])*20, (int(part[-1])+1)*20
        spans.append(dict(start_ms=start, end_ms=end, silence_before_ms=start-previous))
        previous = end
    return spans


class Course:
    labels = LABELS

    def __init__(self):
        self.items, self.cues = read_script()

    def summary(self):
        return dict(cues=self.cues, labels=LABELS, reading_count=6,
                    estimated=[round(len(t[2].replace('\n', ''))/6.47 + 9*.7) for t in self.items])

    def review(self, raw, index):
        stats = inspect(raw, index, items=self.items)
        spans = windows(raw)
        if not spans:
            stats['warnings'].append('声を区別できませんでした。試聴してください')
        elif stats['seconds'] < 20:
            stats['warnings'].append('短い収録です。意図したところまで入ったか確認してください')
        stats['spans'] = spans
        return stats

    def metadata(self, index, label, raw, stats):
        if label is not None and (label not in LABELS or not stats['spans'] or stats['peak_dbfs'] <= -85):
            raise RequestError('BAD_RECORDING_LABEL')
        return dict(collection=COLLECTION, cue=self.cues[index], prompt_is_transcript=False,
                    mode='reading' if index < 6 else 'own_words', self_label=label,
                    label_scope='scene' if label else None,
                    purpose='local_personalization_candidate' if label else 'local_evaluation_only',
                    pcm_sha256=sha256(raw).hexdigest(), **stats)

    def report(self, root, analyze=False):
        total = count = labelled = 0
        for i, item in enumerate(self.items):
            path = latest(root, i, items=self.items)
            if not path:
                print(f'{i+1:02d}　未収録　{item[1]}')
                continue
            try:
                raw = read_take(path, i, items=self.items)
                meta = json.loads(path.read_text())
                if (not isinstance(meta, dict) or meta.get('collection') != COLLECTION or meta.get('item') != i+1
                        or meta.get('file') != path.with_suffix('.wav').name
                        or meta.get('pcm_sha256') != sha256(raw).hexdigest()):
                    raise ValueError()
                stats = self.review(raw, i)
                label = LABELS.get(meta.get('self_label'))
            except (OSError, ValueError, TypeError, wave.Error, EOFError, RequestError):
                print(f'{i+1:02d}　保存ファイルを確認してください')
                continue
            count += 1
            labelled += bool(label)
            total += stats['seconds']
            print(f"{i+1:02d}　{stats['seconds']:.1f}秒　{label or '未指定'}　有音区間 {len(stats['spans'])}件",
                  *stats['warnings'])
            if analyze:
                from ravora.host_acoustics import analyze as measure, delivery_point
                from ravora.live_handsfree import host_wave
                usable = 0
                for span in stats['spans']:
                    if not 600 <= span['end_ms']-span['start_ms'] <= 5400:
                        continue
                    start = max(0, span['start_ms']-160)*RATE//1000
                    end = (span['end_ms']+160)*RATE//1000
                    f = measure(host_wave(raw[start*2:end*2]))
                    usable += delivery_point(f) is not None
                print(f'    短い声の比較に使える区間 {usable}件')
        print(f'保存 {count}/12 場面　合計 {total:.1f}秒　本人の指定あり {labelled}場面')


def run(args, directory):
    course = Course()
    root = directory / COLLECTION
    if root.is_symlink():
        raise SystemExit('Choose a regular recording directory')
    if args.status or args.analyze:
        course.report(root, args.analyze)
    elif args.list:
        print(SCRIPT.read_text(encoding='utf-8'))
    else:
        os.umask(0o077)
        with exclusive(directory):
            root.mkdir(mode=0o700, exist_ok=True)
            if root.is_symlink() or root.stat().st_mode & 0o077:
                raise SystemExit('非公開の録音ディレクトリを確認してください。')
            if args.web:
                from cohost_recorder_web import serve
                serve(root, args.port, args.device, course=course)
            elif sys.stdin.isatty():
                menu(root, args.device, course=course)
            else:
                raise SystemExit('対話端末で起動するか --web を付けてください。')

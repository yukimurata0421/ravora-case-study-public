"""同じ質問・文字起こしに対するJEV二版の判定をオフラインで比較する。

入力は非公開のJSONL。1行は case, phase, expected, results を持つ。
results は各版の model, request_sha（modelを除く要求のSHA-256）, raw
（answers）を持つ2要素の配列。文字起こしと音声は不要。
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
from statistics import mean

from ravora.host_delivery import LABELS, parse_estimate
from ravora.jev_models import BASELINE, LTS, SCHEDULED_MODELS


def metrics(pairs):
    """保留は再現率の分母に含め、発話ごとに一度だけ数える。"""
    counts = Counter(pairs)
    cells = {}
    for label in LABELS:
        tp = counts[label, label]
        actual = sum(n for (a, b), n in counts.items() if a == label)
        predicted = sum(n for (a, b), n in counts.items() if b == label)
        cells[label] = dict(support=actual, tp=tp, fp=predicted-tp,
                            precision=tp/predicted if predicted else None,
                            recall=tp/actual if actual else None,
                            f1=2*tp/(actual+predicted) if actual+predicted else None)
    hit = sum(row['tp'] for row in cells.values())
    held = sum(n for (a, b), n in counts.items() if not b)
    return dict(total=counts.total(), hit=hit, held=held, wrong=counts.total()-hit-held,
                macro_f1=mean(row['f1'] for row in cells.values() if row['f1'] is not None),
                by_label=cells, errors={f'{a}>{b or "hold"}': n for (a, b), n in counts.items() if a != b})


def compare(rows):
    seen = set()
    groups = {}
    for row in rows:
        phase, expected, key = row['phase'], row['expected'], row['case']
        if phase not in ('partial', 'final') or expected not in LABELS or not key or (phase, key) in seen:
            raise ValueError('Invalid or duplicated case')
        seen.add((phase, key))
        results = row['results']
        if len(results) != 2 or {r['model'] for r in results} != set(SCHEDULED_MODELS):
            raise ValueError('Expected exactly one response from each pinned model')
        digest = results[0]['request_sha']
        if not re.fullmatch('[0-9a-f]{64}', digest) or results[1]['request_sha'] != digest:
            raise ValueError('Different request bodies')
        group = groups.setdefault(phase, {})
        for result in results:
            model, answers = result['model'], result['raw']
            # 確率の検査と採用条件は実際の会話と共有する。途中の僅差も首位集計には残す。
            raw = parse_estimate(answers, '', model=model)
            if raw is None:
                raise ValueError('Missing or malformed classification')
            group.setdefault(model+'/top1', []).append((expected, raw.candidate))
            for policy in ((BASELINE, LTS) if model == LTS else (BASELINE,)):
                item = parse_estimate(answers, '', partial=phase == 'partial', model=policy)
                name = model + ('/original' if model != policy else '/selected')
                group.setdefault(name, []).append((expected, item.label if item else ''))
    if not seen:
        raise ValueError('No pairs')
    return {phase:{name:metrics(pairs) for name, pairs in group.items()}
            for phase, group in groups.items()}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    with parser.parse_args().input.open(encoding='utf-8') as source:
        print(json.dumps(compare(map(json.loads, source)), ensure_ascii=False, indent=2))

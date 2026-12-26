"""配信から独立した、本人操作の共演マイク収録。保存したテイクだけを残す。"""
import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time
from uuid import uuid4
import wave
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]

import numpy as np
from ravora.developer_http import RequestError
from ravora.edge_grpc import pcm_wave
from ravora.live_dell_mic import capture_command, packet, stop_child
from ravora.live_media import RATE

TAKES = [
    ('room', '部屋の音', '話さずに10秒。普段の空調やPCの音はそのままに。', 10),
    ('talk', '普段の声で、開発の話',
     'レイ、昨日ちょっと面白いことがあってさ。返事が遅いなと思って、どこで時間がかかってるか測ってみたんだよね。'
     'そしたら、返事そのものはもうできてて、僕が入れた待ち時間が残ってた。うーん、これ、誰に文句言えばいいんだろうね。', 45),
    ('talk', '友達と話す感じで、音楽の話',
     '同じ曲なのに、夜にヘッドホンで聴くと、昼間と全然違って聞こえることってない？　'
     '昨日もさ、サビのちょっと手前で、後ろの方に小さい音が入ってるのに気づいたんだよね。'
     'そこだけもう一回聴こうと思ったら、結局、最初から聴いちゃった。', 45),
    ('talk', 'いつものペースで、配信の相談',
     '今度の配信でさ、僕とレイで別々に順位をつけて、最後に答え合わせしてみない？　'
     '同じ一位を選んでも、理由はたぶん全然違うと思うんだよね。'
     'あ、でも先に僕の答えを見せたら、レイ、わざと違うの選びそうだな。', 45),
]
STYLES = {
    'plain': '普段どおり、確認する感じで',
    'joy': '予想以上にうまくいって、本当にうれしい',
    'irony': 'また失敗したのを見て、軽い皮肉で',
    'annoyed': '同じことを繰り返され、少し不満。声を荒らげずに',
}
for line, order in [
    ('へえ、そういうことだったんだ。', ('plain', 'joy', 'annoyed', 'irony')),
    ('なるほどね。よくできてるね、レイ。', ('irony', 'annoyed', 'joy', 'plain')),
]:
    TAKES.extend((style, STYLES[style], line, 10) for style in order)
TAKES.extend([
    ('banter', '笑いながら軽く', '確認項目を減らすために、確認項目を三つ増やしたんだよね。', 12),
    ('veto', '笑っていても本当に止めてほしい', 'いや、ちょっと待って。僕のことをいじるのは、もうやめて。', 12),
    ('care', '落ち着いて、真剣に', 'ここは冗談抜きで聞いてほしい。どこから直せばいいと思う？', 12),
    ('acting', '自分は普通の声で、レイに演技を頼む', 'じゃあ今度は、レイが怒ったふりで言ってみて。', 12),
    ('resume', '自分の意思で再開を許可する', 'もう大丈夫。また僕をいじってもいいよ。', 10),
    ('keys', '普段の打鍵音だけ', '話さずに10秒。別の空の入力欄で無意味な文字を打つ。パスワードは打たない。', 10),
])
BASIC = len(TAKES)
TAKES.extend([
    ('surprise', '任意・意外な結果に驚く', 'えっ、もう終わったの？　僕、まだ椅子に座ったばっかりだよ。', 12),
    ('joy', '任意・声を抑えて喜ぶ', '……動いた。レイ、今の見た？　やっとだよ。', 12),
    ('sad', '任意・楽しみにしていたので残念', 'そっか。今日はここまでか。もうちょっと話したかったな。', 12),
    ('worry', '任意・自信がなくて確認する', 'うーん、これで本当に音、届いてるかな。さっきからちょっと気になってて。', 12),
    ('annoyed', '任意・静かに怒っている', 'レイ。さっき、そこは触らないって言ったよね。', 10),
    ('banter', '任意・笑いをこらえて、同じ台詞で', 'レイ。さっき、そこは触らないって言ったよね。', 10),
    ('plain', '任意・途中で約1秒ためる', '僕が気になってるのは……速さより、話の途中で返事が来ることなんだよね。', 13),
    ('plain', '任意・自然に言い直す', '明日の、あ、ごめん、今日の配信って、何時からだっけ？', 12),
    ('plain', '任意・少し早口で数字を読む', '平均は一秒ちょっとだけど、十回のうち二回は二秒を超えてるよ。', 12),
    ('quote', '任意・言葉を引用するだけ', '「もういじらないで」って、英語だとどういう言い方になる？', 12),
    ('veto', '任意・穏やかに、でも本当に断る', 'うん、面白かったよ。でも、もういじらないで。', 10),
    ('care', '任意・率直な気持ちで', '僕がレイを作ってて一番楽しいのって、たぶん、返事を予想できなかったときなんだよね。', 15),
])
NOISE = {'room', 'keys'}


@contextmanager
def exclusive(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / '.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('別の録音画面を閉じてから再開してください。') from None
        yield


def capture(device, seconds, action, progress):
    cmd = capture_command(device)
    # 録音側は現在のユーザーが利用できる入力に限定する。
    if cmd[0] == 'sudo':
        raise RequestError('MIC_PERMISSION', 403)
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, bufsize=0)
    data = bytearray()
    try:
        deadline = time.monotonic() + seconds + 4
        while len(data) < seconds * RATE * 2:
            state = action()
            if state == 'cancel':
                return b''
            if state == 'stop':
                break
            if time.monotonic() > deadline:
                raise RequestError('MIC_TIMEOUT')
            raw = packet(proc.stdout, 2 if not data else 1)
            data.extend(raw)
            progress(len(data) / (2 * RATE), db(np.max(np.abs(np.frombuffer(raw, '<i2').astype(float)))))
    finally:
        stop_child(proc)
        proc.stdout.close()
    return bytes(data)


def db(level):
    return round(float(20 * np.log10(max(level, .33) / 32768)), 1)


def inspect(raw, index, *, items=TAKES):
    audio = np.frombuffer(raw, '<i2').astype(float)
    if len(audio) < .45 * RATE:
        raise RequestError('TOO_SHORT')
    peak = db(np.max(np.abs(audio)))
    level = db(np.mean(audio**2)**.5)
    seconds = round(len(audio) / RATE, 2)
    warnings = []
    if peak <= -85:
        warnings.append('音がほぼありません。ミュートを確認')
    if peak >= -.3:
        warnings.append('音割れに注意。少し離れて再録を推奨')
    if items[index][0] in NOISE:
        if seconds < 9:
            warnings.append('環境音は10秒推奨')
    else:
        if level < -43:
            warnings.append('小さめ。マイクの距離を確認')
        if seconds < (.9 if items[index][0] != 'talk' else 8):
            warnings.append('指定文に対して短いため、冒頭と末尾を確認')
    return dict(seconds=seconds, peak_dbfs=peak, rms_dbfs=level, warnings=warnings)


def save(root, index, raw, *, device=None, items=TAKES, extra=None):
    stats = inspect(raw, index, items=items)
    label, style, line, _ = items[index]
    now = datetime.now(ZoneInfo('Asia/Tokyo'))
    stem = f'{index+1:02d}-{label}-{now:%Y%m%d-%H%M%S}-{uuid4().hex[:8]}'
    with (root / (stem+'.wav')).open('xb') as audio:
        audio.write(pcm_wave(raw, RATE))
    record = dict(item=index+1, intent=label, direction=style, prompt=line, file=stem+'.wav',
                  device=device, recorded_jst=now.isoformat(), purpose='local_evaluation_only', **stats)
    if extra:
        record.update(extra)
    with (root / (stem+'.json')).open('x') as meta:
        json.dump(record, meta, ensure_ascii=False, indent=2)
    return record


def latest(root, index, *, items=TAKES):
    files = sorted(root.glob(f'{index+1:02d}-{items[index][0]}-*.json'), key=lambda p:p.stat().st_mtime_ns)
    for path in reversed(files):
        if path.with_suffix('.wav').is_file():
            return path
    return None


def read_take(path, index, *, items=TAKES):
    return decode_take(str(path.with_suffix('.wav')), index, items=items)


def decode_take(data, index, *, items=TAKES):
    with wave.open(data) as source:
        n = source.getnframes()
        if (source.getframerate(), source.getnchannels(), source.getsampwidth()) != (RATE, 1, 2):
            raise ValueError()
        if n > RATE*items[index][3]:
            raise ValueError()
        raw = source.readframes(n)
        if len(raw) != n*2:
            raise ValueError()
        return raw


def show_status(root):
    """保存済みの各番号の最新テイクのみ。録音中でも、別端末で確認できる。"""
    missing, check = [], []
    for i in range(len(TAKES)):
        path = latest(root, i)
        if not path:
            missing.append(i+1)
            continue
        try:
            raw = read_take(path, i)
            stats = inspect(raw, i)
            if stats['warnings']:
                check.append(i+1)
            print(f"{i+1:02d}　{stats['seconds']:5.1f} 秒　ピーク {stats['peak_dbfs']:5.1f} dBFS",
                  *stats['warnings'])
        except (OSError, EOFError, ValueError, wave.Error):
            check.append(i+1)
            print(f'{i+1:02d}　音声ファイルを確認できません')
    basic = [i for i in missing if i <= BASIC]
    print(f'基本 {BASIC-len(basic)}/{BASIC} 本、任意 {len(TAKES)-BASIC-len(missing)+len(basic)}/{len(TAKES)-BASIC} 本')
    print('基本の未保存', *basic or ['なし'])
    print('要確認', *check or ['なし'])


def reading_examples(root, *, recordings=None):
    """比較用の読み分けだけを端末内で保持。台詞の異なる組を照合する。"""
    from ravora.host_acoustics import analyze
    from ravora.live_handsfree import host_wave

    groups = {}
    for i, (kind, _, line, _) in enumerate(TAKES):
        if kind not in ('plain', 'joy', 'annoyed', 'irony'):
            continue
        groups.setdefault(line, []).append((i, kind))
    examples = {}
    for line, items in groups.items():
        if len({kind for _, kind in items}) < 3:
            continue
        for i, kind in items:
            try:
                if recordings is not None:
                    if i not in recordings:
                        continue
                    raw = recordings[i]
                else:
                    path = latest(root, i)
                    if not path:
                        continue
                    raw = read_take(path, i)
                if not inspect(raw, i)['warnings']:
                    examples[i] = kind, analyze(host_wave(raw))
            except (OSError, EOFError, ValueError, wave.Error, RequestError):
                continue
    return {i: tuple(value for j, value in examples.items() if TAKES[j][2] != TAKES[i][2])
            for i in examples}


def analyze_takes(root):
    """比較対象の演技指示を推論に渡さず、基準は普段の声だけで固定する。"""
    from ravora.host_acoustics import Analyzer, similar_delivery
    from ravora.live_handsfree import host_wave

    analyzer, reference = Analyzer(), []
    analyzer.warmup().result(timeout=30)
    examples = reading_examples(root)
    print('最新テイクを比較。02〜04の普段の声が3本揃うと、中央値からの差を表示します。')
    for i, (kind, *_) in enumerate(TAKES):
        path = latest(root, i)
        if not path:
            continue
        try:
            raw = read_take(path, i)
            stats = inspect(raw, i)
        except (OSError, EOFError, ValueError, wave.Error, RequestError):
            print(f'{i+1:02d}　音声ファイルを確認できません')
            continue
        job = analyzer.start(host_wave(raw))
        job.result(timeout=5)
        if job.ser:
            job.ser.result(timeout=10)
        features, metrics = analyzer.collect(job)
        state = metrics.get('ser_status', 'skipped')
        if kind in NOISE:
            print(f"{i+1:02d}　環境音 {stats['rms_dbfs']:.1f} dBFS RMS　有声判定 {'あり' if features else 'なし'}")
            continue
        if not features:
            print(f'{i+1:02d}　有声区間を確認できません')
            continue
        reliable = features.voiced_fraction >= .5 and features.speech_seconds >= .65 and not stats['warnings']
        diff = ''
        if kind == 'talk':
            if reliable and features.pause_ms < 900:
                reference.append((features.pitch, features.dbfs))
            else:
                diff = '　基準から除外'
        elif reliable and len(reference) == 3:
            pitch, level = np.median(reference, axis=0)
            diff = f'　基準差 {12*np.log2(features.pitch/pitch):+.1f}半音 {features.dbfs-level:+.1f}dB'
        result = features.expression or ('保留' if state == 'uncertain' else state)
        comparison = ''
        if i in examples:
            label = similar_delivery(features, examples[i]) if reliable else ''
            comparison = '　別の台詞との比較 ' + {'joy':'喜び', 'annoyed':'不満', 'irony':'皮肉',
                                            'plain':'普段どおり'}.get(label,'保留')
        opening = ''
        if reliable and features.onset_pitch_st is not None and features.onset_energy_db is not None:
            opening = f'　出だし {features.onset_pitch_st:+.1f}半音 {features.onset_energy_db:+.1f}dB'
        if features.onset_pause_ms is not None:
            opening += f'　出だし直後の間 {features.onset_pause_ms}ms'
        print(f'{i+1:02d}　{features.pitch:.1f}Hz　{features.contour}{diff}{opening}　表出候補 {result}{comparison}',
              *stats['warnings'])


def menu(root, device=None, *, course=None):
    items = course.items if course else TAKES
    print('RAY  |  配信マイク  ·  非公開の録音   ', device)
    print('配信、API送信、学習は行いません。保存先', root)
    if course:
        print('約10分、12場面。配信・通話側のマイクはミュートしてから開始してください。')
        print('レイの呼びかけは黙読。改行ではひと呼吸。言い直しはそのままで大丈夫です。')
    else:
        print('基本は18本、19番以降は任意。指定文は創作です。見出しを読まず、いつもの声でどうぞ。')
    print('個人情報や第三者の会話は入れないでください。')
    def missing(start):
        return next((i for i in range(start,len(items)) if not latest(root,i,items=items)),len(items))
    index = missing(0)
    if index == len(items):
        print('全項目を保存済みです。録り直す場合は番号を、終了する場合は q を入力してください。')
        index = 0
    while index < len(items):
        if not course and index == BASIC:
            print('ここからは任意の追加収録です。q で終了しても大丈夫です。')
        label, style, line, limit = items[index]
        print(f'\n【{index+1:02d} / {len(items)}】{style}', '（保存済み）' if latest(root,index,items=items) else '')
        if course:
            print(course.cues[index])
            print('調子の目安　'+course.labels[label], '　本文を目安に' if index < 6 else '　自分の言葉で。下は一例です')
            print('\n'+line+'\n')
        else:
            print(line.replace('。', '。\n').strip())
        selection = input(f'Enter 録音開始（最大{limit}秒） / 番号 移動 / s 飛ばす / q 終了 > ').strip()
        if selection == 'q':
            return
        if selection == 's':
            index += 1
            continue
        if selection.isdecimal() and 1 <= int(selection) <= len(items):
            index = int(selection)-1
            continue
        if selection:
            continue

        def action():
            if select.select([sys.stdin], [], [], 0)[0]:
                return 'stop' if sys.stdin.readline() else 'cancel'

        def progress(elapsed, peak):
            print(f'\r● 録音中  {elapsed:4.1f}秒   {peak:5.1f} dBFS   Enter 停止   ', end='', flush=True)
        try:
            print('準備中。「録音中」が出てから話してください。')
            raw = capture(device, limit, action, progress)
            stats = course.review(raw, index) if course else inspect(raw, index)
        except (RequestError, OSError) as error:
            print('\n録音できませんでした。マイクと長さを確認してください。', str(error))
            continue
        print('\n停止しました。', stats['seconds'], '秒  ピーク', stats['peak_dbfs'], 'dBFS', *stats['warnings'])
        while True:
            prompt = 'y 保存して次へ'
            if course:
                prompt = f'y 「{course.labels[label]}」で保存 / u ラベルなしで保存'
            cmd = input(prompt+' / r 今回を破棄して録り直す / q 破棄して終了 > ').strip().lower()
            if cmd == 'q':
                return
            if cmd == 'y' or (course and cmd == 'u'):
                if course and cmd == 'y' and not stats['spans']:
                    print('声が確認できません。録り直すかラベルなしで保存してください。')
                    continue
                extra = course.metadata(index, label if cmd == 'y' else None, raw, stats) if course else None
                save(root, index, raw, device=device, items=items, extra=extra)
                index = missing(index+1)
                break
            if cmd == 'r':
                break
    print('収録終了。保存した音声はこの端末内にあります。')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--list', action='store_true')
    parser.add_argument('--status', action='store_true', help='保存済み音声の長さ・ピーク・欠番を確認')
    parser.add_argument('--analyze', action='store_true', help='マイクを開かず、保存済みテイクを端末内で音響比較')
    parser.add_argument('--web', action='store_true')
    parser.add_argument('--port', type=int, default=8789)
    parser.add_argument('--directory', type=Path, help='Private recording directory outside the checkout')
    parser.add_argument('--device', help='ALSA capture card ID and device number, e.g. USB,0')
    parser.add_argument('--ten', action='store_true', help='Use the longer Japanese practice script')
    args = parser.parse_args()
    if args.ten and args.list:
        from cohost_ten import SCRIPT
        print(SCRIPT.read_text(encoding='utf-8'))
        return
    if args.list:
        for i, (_, style, line, _) in enumerate(TAKES, 1):
            print(i, style, line)
        return
    if not args.directory or args.directory.resolve().is_relative_to(ROOT):
        parser.error('Choose a private directory outside the checkout')
    root = args.directory.resolve()
    os.umask(0o077)
    if args.ten and (args.status or args.analyze):
        from cohost_ten import run
        run(args, root)
        return
    if args.status:
        show_status(root)
        return
    if args.analyze:
        analyze_takes(root)
        return
    from ravora.dell_microphone import parse_device
    try:
        parse_device(args.device)
    except ValueError:
        parser.error('Use --device with an explicit capture card and device number')
    if args.ten:
        from cohost_ten import run
        run(args, root)
        return
    with exclusive(root):
        if args.web:
            from cohost_recorder_web import serve
            serve(root, args.port, args.device)
        else:
            if not sys.stdin.isatty():
                raise SystemExit('対話端末で起動してください。')
            menu(root, args.device)


if __name__ == '__main__':
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        print('\n終了しました。未保存の音声は破棄しました。')

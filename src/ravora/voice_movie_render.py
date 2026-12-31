"""Render two local PCM tracks and their numeric timing events into an MP4."""

from bisect import bisect_right
from collections import defaultdict
from functools import lru_cache
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import time

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    Image = ImageDraw = ImageFont = None

FFMPEG = '/usr/bin/ffmpeg'
FONT = '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'
FONTS = {
    'jp': FONT,
    'mono': '/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf',
    'en': '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
}

WIDTH, HEIGHT, FPS = 1280, 720, 24
LEFT, RIGHT, WINDOW = 220, 1224, 7000
INK, MUTED, GRID = '#f3f7fa', '#a3b5c8', '#28394b'
MINT, SKY = '#65e2c3', '#72beff'
LANES = (
    ('MIC', 'Input', SKY),
    ('STT', 'Decode', '#8da6ff'),
    ('DB', 'Lookup', '#ffbc77'),
    ('JEV', 'Cues', '#f090cb'),
    ('LLM', 'Reply', '#bc9bff'),
    ('TTS', 'Speech', '#ff9073'),
    ('RAY', 'Output', MINT),
)
TICKS = {
    'partial': 1,
    'final': 1,
    'stt_read': 1,
    'db_preview': 2,
    'db_final': 2,
    'db_count': 2,
    'jev': 3,
    'jev_ok': 3,
    'model_send': 4,
    'model_wire': 4,
    'model_delta': 4,
    'model_first': 4,
    'tts_part': 5,
    'tts_pcm': 5,
    'transmit': 5,
}
STARTS = {'jev': 3, 'model_send': 4, 'tts_part': 5}
ENDS = {'jev_ok': 3, 'jev_error': 3, 'jev_drop': 3, 'model_end': 4, 'model_error': 4, 'tts_part_end': 5}


def ready():
    return Image is not None and Path(FFMPEG).is_file() and all(Path(path).is_file() for path in FONTS.values())


@lru_cache(maxsize=24)
def font(size, face):
    return ImageFont.truetype(FONTS[face], size)


def label(draw, x, y, text, size, color=INK, face='jp', anchor='lm'):
    draw.text((x, y), text, fill=color, font=font(size, face), anchor=anchor)


def peaks(raw, rate):
    """Take the peak in each 20 ms window to keep quiet speech visible."""
    samples = memoryview(raw).cast('h')
    step = rate // 50
    return [
        round(19 * (max(map(abs, samples[i : i + step])) / 32768) ** 0.48)
        for i in range(0, len(samples), step)
    ]


def timeline(events):
    # Match first sound with the accepted generation branch.
    metrics, gaps, marks, pending = [], [], [], {}

    def delta(stop, start):
        return stop - start if start is not None and stop is not None and stop >= start else None

    turns = defaultdict(dict)
    for at, n, k, b, x, y in events:
        t = turns[n]
        if k in STARTS:
            pending[n, x if k == 'jev' else b, STARTS[k]] = at
        if k in ENDS:
            lane = ENDS[k]
            if (begin := pending.pop((n, x if lane == 3 else b, lane), None)) is not None:
                marks.append((begin, at, lane, True))
        if k == 'drop':
            for key in list(pending):
                if key[:2] == (n, b) and key[2] != 3:
                    marks.append((pending.pop(key), at, key[2], True))
        if k in TICKS:
            marks.append((at, at, TICKS[k], False))
        elif k in ('db_pg', 'db_redis', 'db_sqlite', 'db_sql'):
            marks.append((at - max(0, y / 1000), at, 2, False))
        elif k == 'stt_done':
            marks.append((at - max(0, y), at, 1, True))
        if k not in (
            'mic',
            'voice',
            'final',
            'signal',
            'adopt',
            'transmit',
            'model_send',
            'model_wire',
            'model_first',
            'tts_part',
            'tts_raw',
            'tts_pcm',
        ):
            continue
        if k in ('mic', 'signal', 'voice') and k in t:
            continue
        if k == 'adopt':
            t['model'] = y or b
            t['audio'] = b if x else 0
        elif k == 'transmit':
            if 'transmit' in t:
                continue
            t['audio'] = b
            t['transmit'] = at
        elif k in ('voice', 'final', 'signal', 'mic'):
            t[k] = at
        else:
            t.setdefault((k, b), at)
        m, a = t.get('model', 0), t.get('audio', 0)
        first = delta(t.get('signal'), t.get('voice'))
        if k == 'signal' and first is not None:
            gaps.append((t['voice'], at))
        if 'mic' in t and (not metrics or n >= metrics[-1][1]):
            metrics.append(
                (
                    at,
                    n,
                    first,
                    delta(t.get('final'), t.get('voice')),
                    delta(t.get(('model_first', m)), t.get(('model_wire', m), t.get(('model_send', m)))),
                    delta(t.get(('tts_raw', a), t.get(('tts_pcm', a))), t.get(('tts_part', a))),
                )
            )
    return metrics, gaps, sorted(marks)


def backdrop():
    base = Image.new('RGB', (WIDTH, HEIGHT), '#0d131c')
    d = ImageDraw.Draw(base)
    for j, h in enumerate([6, 16, 28, 19, 9]):
        d.rounded_rectangle((44 + 7 * j, 43 - h // 2, 47 + 7 * j, 43 + h // 2), 2, MINT)
    label(d, 92, 42, 'RAY', 31, INK, 'en')
    d.line((187, 28, 187, 58), GRID, 2)
    label(d, 211, 42, 'Voice monitor', 22)
    label(d, 1237, 43, 'VOICE   /   TIMELINE', 16, MUTED, 'mono', 'rm')
    d.rounded_rectangle((40, 85, 1240, 217), 16, '#152130', outline=GRID)
    d.rounded_rectangle((40, 85, 402, 217), 16, '#14332f')
    for x, title in [
        (64, 'Speech end → playback'),
        (431, 'Speech end → final'),
        (712, 'Request → reply'),
        (992, 'Synthesis → PCM'),
    ]:
        label(d, x, 117, title, 20, MINT if x == 64 else MUTED)
    for x in (683, 963):
        d.line((x, 109, x, 193), GRID, 2)
    label(d, 44, 257, 'Timing', 23)

    d.rounded_rectangle((40, 287, 1240, 651), 13, '#131d29', outline=GRID)
    for lane, (symbol, title, color) in enumerate(LANES):
        y = 314 + lane * 51
        if lane:
            d.line((56, y - 26, 1224, y - 26), '#223042')
        label(d, 59, y, symbol, 20, color, 'mono')
        label(d, 115, y, title, 17, INK)
        if lane in (0, 6):
            d.line((LEFT, y, RIGHT, y), GRID)
    label(d, 44, 682, 'In', 17, SKY)
    label(d, 96, 682, 'Mic', 17, INK)
    label(d, 207, 682, 'Out', 17, MINT)
    label(d, 259, 682, 'Reply', 17, INK)
    label(d, 391, 682, 'Dotted lines mark speech end and the first reply signal.', 17, MUTED)
    return base


def frames(mic, ray, events, duration):
    waves = [peaks(mic, 16000), peaks(ray, 48000)]
    records, gaps, marks = timeline(events)
    base = backdrop()
    stamps = [row[0] for row in records]
    end_times = [row[1] for row in gaps]
    cached = None
    buckets = defaultdict(list)
    for span in marks:
        for i in range(max(0, int(span[0] // 1000)), int(span[1] // 1000) + 1):
            buckets[i].append(span)
    for frame in range(ceil(duration * FPS / 1000)):
        now = min(duration, (frame + 1) * 1000 / FPS)
        idx = bisect_right(stamps, now) - 1
        data = records[idx][1:] if idx >= 0 else (0, None, None, None, None)
        if data != cached:
            cached = data
            hud = base.copy()
            d = ImageDraw.Draw(hud)
            for x, ms in zip((64, 431, 712, 992), data[1:]):
                primary = x == 64
                text = '—' if ms is None else (f'{ms / 1000:.3f}' if primary else str(round(ms)))
                label(d, x, 171, text, 50 if primary else 42, MINT if primary else INK, 'mono')
                if ms is not None:
                    label(
                        d,
                        x + int(d.textlength(text, font=font(50 if primary else 42, 'mono'))) + 10,
                        180,
                        's' if primary else 'ms',
                        23,
                        MINT if primary else MUTED,
                        'mono',
                    )
        canvas = hud.copy()
        d = ImageDraw.Draw(canvas)
        # Show the preceding seven seconds without revealing future samples.
        left = max(0, now - WINDOW)

        def pos(t):
            return min(RIGHT, max(LEFT, round(LEFT + (t - left) * (RIGHT - LEFT) / WINDOW)))

        for i in range(ceil(left / 1000), int((left + WINDOW) // 1000) + 1):
            x = pos(i * 1000)
            d.line((x, 295, x, 642), GRID)
            if x < RIGHT - 20:
                label(d, x, 257, f'{i}s', 16, '#8194ab', 'mono', 'mm' if x > 235 else 'lm')
        for i in range(int(left // 1000), int(now // 1000) + 1):
            for start, end, lane, span in buckets[i]:
                if end < left or start > now or int(max(start, left) // 1000) != i:
                    continue
                y = 314 + lane * 51
                a, b = pos(start), pos(min(now, end))
                if span:
                    d.rectangle(
                        (a, y - 6, max(a, b), y + 6),
                        fill=('#354164', '#433647', '#39465e', '#553654', '#453a66', '#5c3c37')[lane],
                    )
                else:
                    d.rectangle((a, y - 10, max(a + 2, b), y + 10), fill=LANES[lane][2])
        for lane, wave in zip((0, 6), waves):
            y = 314 + lane * 51
            for j in range(ceil(left / 20), min(len(wave), int(now / 20))):
                if wave[j]:
                    x = pos(j * 20)
                    d.line((x, y - wave[j], x, y + wave[j]), LANES[lane][2], 2)
        gi = bisect_right(end_times, now) - 1
        if gi >= 0 and gaps[gi][0] >= left:
            start, end = gaps[gi]
            a, b = pos(start), pos(end)
            for x, color in ((a, SKY), (b, MINT)):
                for y in range(296, 644, 10):
                    d.line((x, y, x, y + 4), color)
            d.line((a, 641, b, 641), MINT, 2)
        x = pos(now)
        d.line((x, 292, x, 644), '#e5eef7')
        d.polygon([(x - 5, 290), (x + 5, 290), (x, 298)], fill=INK)
        label(
            d,
            1237,
            683,
            f'{int(now // 60000):02}:{int(now / 1000) % 60:02}.{int(now % 1000) // 10:02}',
            19,
            INK,
            'mono',
            'rm',
        )
        yield canvas


def encode(mic, ray, events, duration, stopped):
    # Only raw PCM, generated RGB and fixed local arguments reach the encoder.
    with TemporaryDirectory(prefix='ray-clip-') as folder:
        root = Path(folder)
        (root / 'mic').write_bytes(mic)
        (root / 'ray').write_bytes(ray)
        out = root / 'clip.mp4'
        cmd = [
            FFMPEG,
            '-nostdin',
            '-v',
            'error',
            '-filter_threads',
            '1',
            '-filter_complex_threads',
            '1',
            '-f',
            'rawvideo',
            '-pix_fmt',
            'rgb24',
            '-s',
            '1280x720',
            '-r',
            str(FPS),
            '-i',
            'pipe:0',
            '-f',
            's16le',
            '-ar',
            '16000',
            '-ac',
            '1',
            '-i',
            'mic',
            '-f',
            's16le',
            '-ar',
            '48000',
            '-ac',
            '1',
            '-i',
            'ray',
            '-filter_complex',
            '[1:a]aresample=48000[m];[m][2:a]amix=inputs=2:normalize=0,alimiter=limit=0.95:level=0:latency=1[a]',
            '-map',
            '0:v',
            '-map',
            '[a]',
            '-c:v',
            'libx264',
            '-threads',
            '2',
            '-preset',
            'veryfast',
            '-crf',
            '19',
            '-maxrate',
            '2500k',
            '-bufsize',
            '5000k',
            '-pix_fmt',
            'yuv420p',
            '-g',
            '48',
            '-c:a',
            'aac',
            '-ar',
            '48000',
            '-ac',
            '2',
            '-b:a',
            '160k',
            '-movflags',
            '+faststart',
            '-fs',
            '48000000',
            'clip.mp4',
        ]
        deadline = time.monotonic() + 165
        with subprocess.Popen(
            cmd,
            cwd=root,
            env={'LANG': 'C', 'PATH': '/usr/bin:/bin'},
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as proc:
            try:
                for picture in frames(mic, ray, events, duration):
                    if stopped.is_set() or time.monotonic() > deadline:
                        raise TimeoutError
                    proc.stdin.write(picture.tobytes())
                proc.stdin.close()
                if proc.wait(timeout=12) or out.stat().st_size >= 48000000:
                    raise RuntimeError('VIDEO_ENCODING_FAILED')
                return out.read_bytes()
            finally:
                if proc.poll() is None:
                    proc.kill()

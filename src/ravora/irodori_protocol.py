"""RAY 02 調整版。ローカルの同一ユーザーのGPUワーカーだけに本文を渡す。"""
from functools import lru_cache
import json
import os
from pathlib import Path
import socket
import struct

from ravora.irodori_voice import CAPTIONS

VOICE = 'ja-JP-Irodori-v5-PDD2-02-studio-20261220'
CONSOLE_RATE = 48000
GREETING = (VOICE + ' cuda 1\n').encode('ascii')
SIZE = struct.Struct('!I')
MAX_INPUT = 80
MAX_BYTES = 2048


def endpoint():
    runtime = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    return str(Path(runtime) / 'ray-irodori' / 'ja' / 'tts.sock')


def validate(text, acting, rate, pace):
    if (not isinstance(text, str) or not text.strip() or len(text) > MAX_INPUT
            or '\0' in text or not isinstance(acting, str) or acting not in CAPTIONS
            or type(rate) is not int or rate not in (24000, 48000)
            or type(pace) not in (float, int) or pace not in (.82, 1., 1.15)):
        raise ValueError('INVALID_IRODORI_REQUEST')


def peer(sock):
    pid, uid, _ = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != os.getuid() or pid <= 0:
        raise PermissionError('IRODORI_PEER')
    return pid


@lru_cache(maxsize=4)
def _cuda_peer(pid, started):
    proc = Path('/proc') / str(pid)
    maps = (proc/'maps').read_bytes()
    if (b'libtorch_cuda.so' not in maps or b'libcuda.so.' not in maps
            or not any(os.path.realpath(fd) == '/dev/nvidia0' for fd in (proc/'fd').iterdir())):
        raise PermissionError('IRODORI_GPU_REQUIRED')


def _check(sock, stream):
    pid = peer(sock)
    started = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
    _cuda_peer(pid, started)
    if stream.readline(len(GREETING) + 1) != GREETING:
        raise OSError('IRODORI_PROFILE_MISMATCH')
    return pid


def probe():
    source = Path(endpoint())
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(5)
        sock.connect(str(source))
        with sock.makefile('rb') as stream:
            return _check(sock, stream)


def _render_one(text, acting, rate, publish, *, path, timeout, pace):
    validate(text, acting, rate, pace)
    args = json.dumps([text, acting, rate, pace], ensure_ascii=False).encode()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(path)
        with sock.makefile('rb') as stream:
            _check(sock, stream)
            sock.sendall(args + b'\n')
            total = 0
            while True:
                header = stream.read(SIZE.size)
                if len(header) != SIZE.size:
                    raise OSError('IRODORI_INCOMPLETE')
                length, = SIZE.unpack(header)
                if length == 0 and total:
                    return
                total += length
                if not length or length % 2 or total > 30 * 2 * rate:
                    raise OSError('INVALID_IRODORI_PCM')
                data = stream.read(length)
                if len(data) != length:
                    raise OSError('IRODORI_INCOMPLETE')
                publish(data)


def phrases(text):
    """ニュース等の長い原稿だけを分割。文字を捨てず、試聴用の短い区切りは維持する。"""
    if not text.strip() or len(text) > 400:
        raise ValueError('INVALID_IRODORI_TEXT')
    while len(text) > MAX_INPUT:
        cut = max((i+1 for i, ch in enumerate(text[:MAX_INPUT]) if i >= 26 and ch in '。？！、，！？… 　'), default=60)
        if text[:cut].strip():
            yield text[:cut]
        text = text[cut:]
    if text.strip():
        yield text


def render(text, acting, publish, *, rate=24000, path=None, timeout=5., pace=1.):
    for part in phrases(text):
        _render_one(part, acting, rate, publish, path=path or endpoint(), timeout=timeout, pace=pace)

"""RAY 02 専用のローカル日本語音声。モデルを一度だけロードし、発話単位で直列化する。"""
import ctypes as ct
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import time

ROOT = Path.cwd()

from ravora.irodori_protocol import GREETING, MAX_BYTES, SIZE, VOICE, endpoint, peer, validate

REQUIRED = {'models/pre.pt', 'models/decoder/weights.pth', 'models/voice/model.safetensors'}


class Capacity:
    class Memory(ct.Structure):
        _fields_ = [(name, ct.c_ulonglong) for name in ('total', 'free', 'used')]

    def __init__(self):
        self.api = ct.CDLL('libnvidia-ml.so.1')
        self.gpu = ct.c_void_p()
        if self.api.nvmlInit_v2() or self.api.nvmlDeviceGetHandleByIndex_v2(0, ct.byref(self.gpu)):
            raise RuntimeError('IRODORI_NVML')

    def check(self, minimum=460):
        info = self.Memory()
        temp = ct.c_uint()
        if (self.api.nvmlDeviceGetMemoryInfo(self.gpu, ct.byref(info))
                or self.api.nvmlDeviceGetTemperature(self.gpu, 0, ct.byref(temp))):
            raise RuntimeError('IRODORI_NVML')
        free = info.free // 1048576
        if temp.value >= 78 or free < minimum:
            raise ValueError('IRODORI_GPU_CAPACITY')
        return free


def verify():
    manifest = ROOT/'models.sha256'
    expected = os.environ.get('RAVORA_IRODORI_MANIFEST_SHA256')
    data = manifest.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise RuntimeError('IRODORI_MANIFEST')
    checked = set()
    for line in data.decode().splitlines():
        sha, filename = line.split('  ', 1)
        path = (ROOT / filename).resolve(strict=True)
        if not path.is_relative_to(ROOT / 'models') or filename in checked:
            raise RuntimeError('IRODORI_MODEL_PATH')
        with path.open('rb') as file:
            if hashlib.file_digest(file, 'sha256').hexdigest() != sha:
                raise RuntimeError('IRODORI_MODEL_HASH')
        checked.add(filename)
    if not REQUIRED <= checked:
        raise RuntimeError('IRODORI_MANIFEST')


def handle(sock, engine, gpu):
    import numpy as np
    sock.settimeout(5.)
    peer(sock)
    sock.sendall(GREETING)
    with sock.makefile('rb') as stream:
        line = stream.readline(MAX_BYTES + 1)
        if not line:
            return
        if len(line) > MAX_BYTES or not line.endswith(b'\n'):
            raise ValueError('IRODORI_FRAME')
        request = json.loads(line)
        if type(request) is not list or len(request) != 4:
            raise ValueError('IRODORI_REQUEST')
        text, acting, rate, pace = request
        validate(text, acting, rate, pace)
        start = time.monotonic()
        count = 0
        first = 0

        def emit(pcm, native):
            nonlocal count, first
            if rate == 48000:
                pcm = np.rint(native*32768).clip(-32768, 32767).astype('<i2').tobytes()
            if not pcm or len(pcm) % 2 or count + len(pcm) > 30*rate*2:
                raise ValueError('IRODORI_AUDIO_LENGTH')
            sock.sendall(SIZE.pack(len(pcm)) + pcm)
            if not count:
                first = round((time.monotonic()-start)*1000)
            count += len(pcm)

        gpu.check()
        engine.render(text, acting, emit, pace=pace)
        if not count:
            raise ValueError('IRODORI_EMPTY')
        free = gpu.check()
        sock.sendall(SIZE.pack(0))
        print('render', rate, acting, 'samples', count//2, 'first_ms', first, 'total_ms',
              round((time.monotonic()-start)*1000), 'free_mib', free)


def ready():
    address = os.environ.get('NOTIFY_SOCKET')
    if address:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect('\0'+address[1:] if address.startswith('@') else address)
            sock.sendall(b'READY=1\nSTATUS=' + VOICE.encode() + b' CUDA')


def main():
    if Path.cwd() != ROOT or sys.flags.optimize:
        raise RuntimeError('IRODORI_WORKER_ENV')
    os.umask(0o077)
    gpu = Capacity()
    gpu.check(2070)
    verify()
    from ravora.irodori_cuda import StudioEngine
    engine = StudioEngine()
    owned_socket = None
    try:
        probe = bytearray()
        engine.render('レイ、日本語の準備ができたよ。', 'normal', lambda pcm, _: probe.extend(pcm))
        if len(probe) < 4800 or max(memoryview(probe).cast('h')) <= 64:
            raise RuntimeError('IRODORI_WARMUP')
        print('ready', VOICE, 'free_mib', gpu.check(), engine.observed)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            path = Path(endpoint())
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            server.bind(str(path))
            owned_socket = path.lstat()
            path.chmod(0o600)
            server.listen(8)
            ready()
            while True:
                sock, _ = server.accept()
                with sock:
                    try:
                        handle(sock, engine, gpu)
                    except (ValueError, OSError, RecursionError) as exc:
                        # 回線切断時も、処理中のCUDAワーク領域を次の発話と共有しない。
                        print('request_failed', type(exc).__name__,
                              str(exc) if str(exc) == 'IRODORI_GPU_CAPACITY' else '')
                    except Exception as exc:
                        # GPU障害時は別の声やCPUに切り替えず、作り直したプロセスで再開。
                        print('worker_failed', type(exc).__name__)
                        return 1
    finally:
        try:
            if owned_socket is not None and os.path.samestat(path.lstat(), owned_socket):
                path.unlink()
        except FileNotFoundError:
            pass
        finally:
            engine.close()


if __name__ == '__main__':
    raise SystemExit(main())

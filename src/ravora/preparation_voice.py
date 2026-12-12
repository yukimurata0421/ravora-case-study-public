"""Slot-lifetime synthesis through a socket independent of viewer replies."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

ROOT = Path.cwd()


@contextmanager
def local_voice(language, stop, *, data=None, gpu=False, image=None):
    if gpu and language != 'ja':
        raise ValueError('PREPARATION_GPU_REQUIRES_JAPANESE')
    if not isinstance(image, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', image):
        raise ValueError('PREPARATION_VOICE_IMAGE_REQUIRED')
    data = data or ROOT / 'state/tts'
    with TemporaryDirectory(prefix='ray-news-voice-') as temp:
        base = Path(temp)
        socket = base / 'socket'
        socket.mkdir(mode=0o700)
        cid = base / 'id'
        cpus = sorted(os.sched_getaffinity(0))[-2:]
        args = ['docker', 'run', '--detach', '--rm', '--init', '--pull=never', '--cidfile', str(cid),
                '--network=none', '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges',
                '--user', f'{os.getuid()}:{os.getgid()}', '--log-driver=none',
                '--cpus',str(min(1.5,len(cpus))), '--cpuset-cpus',','.join(map(str,cpus)),
                '--memory=4g','--memory-swap=4g','--pids-limit=160','--tmpfs','/tmp:rw,noexec,nosuid,size=256m',
                '-e','OPENBLAS_NUM_THREADS=2','-e','OMP_NUM_THREADS=2',
                '-v',f'{socket}:/socket:rw']
        if not gpu:
            args += ['-e','RAY_PREPARATION_CPU=1']
        if language == 'en':
            assets = data / 'kokoro-82m-v1.0'
            mounts = {assets/'site':'/deps',assets/'model':'/model',ROOT/'scripts/kokoro_socket.py':'/app/voice.py'}
            args += ['-e','HOME=/tmp','-e','PYTHONPATH=/deps','-e','TMPDIR=/phonemes',
                     '--tmpfs','/phonemes:rw,exec,nosuid,size=16m']
            endpoint = socket / 'kokoro.sock'
        else:
            assets = data / 'aivis-1.2.0'
            sub = Path('.local/share/AivisSpeech-Engine')
            (base/'home'/sub/'Logs').mkdir(parents=True)
            mounts = {assets/'engine/Linux-x64':'/engine',ROOT/'scripts/aivis_socket.py':'/app/voice.py'}
            for folder in ('Models','BertModelCaches'):
                mounts[assets/'home-kanon'/sub/folder] = str(Path('/labhome')/sub/folder)
            for name in ('cpuinfo','online','possible','present'):
                mounts[assets/'topology'/name] = '/proc/cpuinfo' if name=='cpuinfo' else '/sys/devices/system/cpu/'+name
            args += ['-e','HOME=/labhome','-e','HF_HUB_OFFLINE=1','-e','TRANSFORMERS_OFFLINE=1',
                     '-w','/engine','-v',f'{base}/home:/labhome:rw']
            if gpu:
                driver = subprocess.check_output(['nvidia-smi', '-i', '0', '--query-gpu=driver_version',
                                                  '--format=csv,noheader'], text=True, timeout=5).strip()
                if not re.fullmatch(r'\d+(?:\.\d+)+', driver):
                    raise ValueError('PREPARATION_GPU_DRIVER_UNKNOWN')
                for device in ('nvidia0', 'nvidiactl', 'nvidia-uvm'):
                    args += ['--device', f'/dev/{device}']
                for library, version in (('cuda','1'), ('nvidia-nvvm','4'),
                                         ('nvidia-ptxjitcompiler','1'), ('nvidia-gpucomp',driver)):
                    name = f'lib{library}.so'
                    mounts[Path(f'/usr/lib/x86_64-linux-gnu/{name}.{driver}')] = f'/driver/{name}.{version}'
                mounts[assets/'cuda'] = '/cuda'
                args += ['-e','CUDA_VISIBLE_DEVICES=0','-e','LD_LIBRARY_PATH=/driver:/cuda']
            endpoint = socket / 'kanon.sock'
        for path,target in mounts.items():
            args += ['-v',f'{path.resolve(strict=True)}:{target}:ro']
        try:
            subprocess.run([*args, image, 'python3','-B','/app/voice.py'], check=True,
                           stdout=subprocess.DEVNULL, timeout=20)
            deadline = monotonic()+90
            while not endpoint.is_socket():
                if stop.wait(.2) or monotonic() >= deadline:
                    raise TimeoutError('PREPARATION_VOICE_NOT_READY')
            yield endpoint
        finally:
            if cid.is_file() and re.fullmatch('[0-9a-f]{64}', identifier := cid.read_text().strip()):
                subprocess.run(['docker','stop','--time','3',identifier], stdout=subprocess.DEVNULL, timeout=12)

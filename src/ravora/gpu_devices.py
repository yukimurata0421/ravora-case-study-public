"""映像と音声のGPUを起動時にUUIDで解決する。未設定の1枚構成は従来どおり。"""
from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path
import re
from uuid import UUID


@dataclass(frozen=True)
class Card:
    uuid: str
    node: str
    name: str

    @property
    def cuda(self):
        return self.uuid or '0'

    @property
    def nodes(self):
        return (self.node, '/dev/nvidiactl', '/dev/nvidia-uvm')


def resolve(identifier, directory=Path('/proc/driver/nvidia/gpus')):
    if not identifier:
        return Card('', '/dev/nvidia0', '')
    if not re.fullmatch(r'GPU-[0-9a-f-]{36}', identifier) or str(UUID(identifier[4:])) != identifier[4:]:
        raise ValueError('INVALID_GPU_UUID')
    for path in directory.glob('*/information'):
        fields = {k.strip():v.strip() for k, v in (s.split(':', 1) for s in path.read_text().splitlines() if ':' in s)}
        if fields.get('GPU UUID') == identifier:
            minor = int(fields['Device Minor'])
            if minor >= 0:
                return Card(identifier, f'/dev/nvidia{minor}', fields['Model'])
    raise RuntimeError('CONFIGURED_GPU_UNAVAILABLE')


@lru_cache(maxsize=2)
def card(role):
    if role not in ('video', 'voice'):
        raise ValueError('INVALID_GPU_ROLE')
    key = 'RAVORA_' + role.upper() + '_GPU'
    if key in os.environ:
        value = os.environ[key]
    else:
        path = Path(os.environ.get('RAVORA_GPU_CONFIG', Path.home()/'.config/ravora/gpu.env'))
        if 'RAVORA_GPU_CONFIG' not in os.environ and not path.exists():
            return resolve('')
        pairs = [line.split('=', 1) for line in path.read_text().splitlines() if line and not line.startswith('#')]
        config = dict(pairs)
        if len(pairs) != 2 or set(config) != {'RAVORA_VIDEO_GPU', 'RAVORA_VOICE_GPU'}:
            raise ValueError('INVALID_GPU_CONFIG')
        value = config[key]
    if not value:
        raise ValueError('MISSING_GPU_UUID')
    return resolve(value)


def select_cuda(role):
    """CUDAを初期化する前、専用プロセス内でのみ呼ぶ。"""
    selected = card(role)
    if selected.uuid:
        os.environ['CUDA_DEVICE_ORDER'] = 'PCI_BUS_ID'
        os.environ['CUDA_VISIBLE_DEVICES'] = selected.uuid


if __name__ == '__main__':
    # 音声コンテナには指定したカードのデバイスだけを渡す。
    voice = card('voice')
    print(voice.cuda, voice.node)

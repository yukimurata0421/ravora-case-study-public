"""GPU requirements for the Japanese scheduled studio, including its private preroll."""
from functools import lru_cache
from pathlib import Path
import re
import socket
import struct

from ravora.avatar_rigs import RIGS
from ravora.adapters.errors import ProviderError
from ravora.settings import SettingsError


def configure(profiles, config):
    from ravora.aivis_voice import KanonSpeech
    from ravora.irodori_speech import IrodoriSpeech
    from ravora.kokoro_voice import KokoroSpeech
    ja, en = profiles['ja'][2], profiles['en'][2]
    live = config['twitch_live']
    if (live.get('video_encoder') != 'h264_nvenc'
            or config.get('program_avatar', {}).get('renderer') not in RIGS
            or not isinstance(ja, (KanonSpeech, IrodoriSpeech)) or not ja.ray_v2 or not isinstance(en, KokoroSpeech)
            or live.get('managed_preparation_voice') is not True
            or live.get('managed_preparation_voice_ja_gpu') is not True
            or live.get('conversation_series_ja_socket') or live.get('conversation_series_ja_lookahead_socket')):
        raise SettingsError('JA_SLOT_GPU_REQUIRED')
    ja.tail_socket = None
    for voice, language in ((ja, 'ja'), (en, 'en')):
        voice.fallback_voice = None
        voice.gpu_required = language


def validate_launch(profiles, config, scene_dir):
    configure(profiles, config)
    if scene_dir is not None:
        raise SettingsError('JA_SLOT_GPU_AVATAR_REQUIRED')


def check_avatar(avatar):
    gpu = avatar.evaluate('window.programAvatar.then(a=>a.gpu)')
    if (avatar.renderer not in RIGS or not isinstance(gpu, str) or 'NVIDIA' not in gpu.upper()
            or re.search('swiftshader|llvmpipe|software|softpipe', gpu, re.I)):
        raise SettingsError('JA_SLOT_GPU_AVATAR_REQUIRED')
    return gpu


@lru_cache(maxsize=8)
def _check_engine(language, pid, started):
    # Only cache success for this process generation. The Aivis relay exits
    # with its engine. Kokoro runs inference in the socket owner itself.
    proc = Path('/proc') / str(pid)
    if language == 'ja':
        children = (proc/'task'/str(pid)/'children').read_text().split()
        engines = [Path('/proc') / child for child in children]
        engines = [p for p in engines if b'--use_gpu' in (p/'cmdline').read_bytes().split(b'\0')]
        if len(engines) != 1:
            raise ProviderError('KANON_GPU_REQUIRED')
        proc = engines[0]
    if 'libonnxruntime_providers_cuda' not in (proc/'maps').read_text():
        raise ProviderError('LOCAL_TTS_CUDA_REQUIRED')


def verify_peer(sock, language):
    # Check the actual connection before sending a query, including on reconnect.
    try:
        pid, _, _ = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        started = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
        _check_engine(language, pid, started)
    except (OSError, ValueError, IndexError, struct.error) as exc:
        raise ProviderError('LOCAL_TTS_GPU_UNVERIFIED') from exc

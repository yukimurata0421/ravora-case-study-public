"""Ray V3 と夜の部屋。起動時に固定バンドルを照合し、姿勢と画角だけをブラウザーへ渡す。"""
from hashlib import sha256
from pathlib import Path
import json
import re

from ravora import ray_v2
from ravora.settings import SettingsError

FOLDER = Path(__file__).resolve().parent / 'web/live/ray-v3'
REQUIRED = {'ray-v3.js', 'assets/parts_meta.json', 'assets/motion_profile.json',
            'assets/room/bg_note.png', 'assets/room/bg_close.png', 'assets/room/bg_tier.png', 'assets/room/bg_judge.png',
            *(f'assets/fonts/{name}.ttf' for name in ('KleeOne-SemiBold', 'ShipporiMincho-Bold',
                                                     'YuseiMagic-Regular', 'ZenMaruGothic-Bold')),
            *(f'assets/room/fg_{n}{g}.png' for n in ('news', 'close', 'tier', 'comment') for g in ('', '_glow'))}
PUBLIC = re.compile(r'assets/(?:parts|mouth_hires|body_hires|room)/[a-zA-Z0-9_]+\.png')
FONT = re.compile(r'assets/fonts/[a-zA-Z0-9-]+\.ttf')
OPENING = dict(board='note', letter=False)


def bind(server, root, section):
    directory = FOLDER.resolve(strict=True)
    manifest = (directory/'manifest.json').read_bytes()
    digest = sha256(manifest).hexdigest()
    if digest != section.get('bundle_sha256'):
        raise SettingsError('PROGRAM_AVATAR_ASSET_CHANGED')
    files = json.loads(manifest)
    if not REQUIRED <= files.keys() or len(files) > 120:
        raise SettingsError('INVALID_PROGRAM_AVATAR_ASSET')
    assets = {'/program-avatar': (
        b'<!doctype html><meta charset="utf-8"><script type="module" src="/ray-v3.js"></script>',
        'text/html; charset=utf-8')}
    for name, expected in files.items():
        font = FONT.fullmatch(name)
        if name not in REQUIRED and not PUBLIC.fullmatch(name) and not font:
            raise SettingsError('INVALID_PROGRAM_AVATAR_ASSET')
        path = (directory/name).resolve(strict=True)
        if not path.is_relative_to(directory) or path.stat().st_size > 12_000_000:
            raise SettingsError('INVALID_PROGRAM_AVATAR_ASSET')
        data = path.read_bytes()
        if sha256(data).hexdigest() != expected:
            raise SettingsError('PROGRAM_AVATAR_ASSET_CHANGED')
        if not font:  # 書体は番組側だけが使う。
            mime = ('application/javascript' if name.endswith('.js') else
                    'application/octet-stream' if name.endswith('.json') else 'image/png')
            assets['/'+name] = data, mime
    scene = getattr(server, 'scene', None)
    if scene is not None:
        from ravora.room_overlay import RoomOverlay
        scene.overlay = RoomOverlay(directory, live=scene.overlay.live, hours=scene.overlay.hours)
    server.program_model = assets
    server.avatar_manifest = dict(type='ray-v3', name='Ray v3', sha256=digest)


def acting(stage, clip):
    """V3の視線と6状態を、番組が確定している状態から選ぶ。"""
    speaking = clip is not None and stage.speaker == 'Ray'
    if stage.host_speaking or stage.speaker == 'Host':
        return 'listen', 'listening'
    if stage.chat_glance:
        return 'chat_read', 'speaking' if speaking else 'listening'
    if stage.thinking:
        return 'think', 'thinking'
    if stage.bookend or getattr(stage.display_topic, 'section', '') == 'question':
        return 'camera', 'speaking' if speaking else 'idle'
    return 'auto', 'speaking' if speaking else 'idle'


def controls(stage, clip, *, lead_frames=0, shot=None):
    face, opening, form, rounded = ray_v2.controls(stage, clip, lead_frames=lead_frames)
    face['gaze'], face['state'] = acting(stage, clip)
    return face, opening, form, rounded, shot or OPENING

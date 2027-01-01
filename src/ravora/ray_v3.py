"""Ray V3 と夜の部屋。起動時に固定バンドルを照合し、姿勢と画角だけをブラウザーへ渡す。"""

from pathlib import Path
import re

from ravora import ray_v2
from ravora.rendering.bundle import load_bundle

FOLDER = Path(__file__).resolve().parent / 'web/live/ray-v3'
REQUIRED = {'ray-v3.js', 'assets/parts_meta.json', 'assets/motion_profile.json',
            'assets/room/bg_note.png', 'assets/room/bg_close.png', 'assets/room/bg_tier.png', 'assets/room/bg_judge.png',
            *(f'assets/fonts/{name}.ttf' for name in ('KleeOne-SemiBold', 'ShipporiMincho-Bold',
                                                     'YuseiMagic-Regular', 'ZenMaruGothic-Bold')),
            *(f'assets/room/fg_{n}{g}.png' for n in ('news', 'close', 'tier', 'comment') for g in ('', '_glow'))}
PUBLIC = re.compile(r'assets/(?:parts|mouth_hires|body_hires|room)/[a-zA-Z0-9_]+\.png')
FONT = re.compile(r'assets/fonts/[a-zA-Z0-9-]+\.ttf')
OPENING = dict(board='note', letter=False)


def _accepts(names):
    return (
        REQUIRED <= names
        and len(names) <= 120
        and all(PUBLIC.fullmatch(n) or FONT.fullmatch(n) for n in names - REQUIRED)
    )


def bind(server, root, section):
    page = b'<!doctype html><meta charset="utf-8"><script type="module" src="/ray-v3.js"></script>'
    bundle = load_bundle(FOLDER.parent, FOLDER.name, section, page, accepts=_accepts)
    scene = getattr(server, 'scene', None)
    if scene is not None:
        from ravora.room_overlay import RoomOverlay

        scene.overlay = RoomOverlay(bundle.directory, live=scene.overlay.live, hours=scene.overlay.hours)
    server.program_model = bundle.assets
    server.avatar_manifest = dict(type='ray-v3', name='Ray v3', sha256=bundle.digest)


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

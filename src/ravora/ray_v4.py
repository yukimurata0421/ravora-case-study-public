"""RAY v4 の配信用 desk。起動前に番組専用の素材だけを照合する。"""
from hashlib import sha256
import json

from ravora import ray_v2, ray_v3
from ravora.settings import SettingsError

FOLDER = 'web/live/ray-v4'
FONTS = {f'assets/fonts/{name}.ttf' for name in (
    'KleeOne-SemiBold', 'ShipporiMincho-Bold', 'YuseiMagic-Regular', 'ZenMaruGothic-Bold')}
PARTS = ('hair_back body_outfit earring_left face_base cheek_blush eye_sclera_L eye_sclera_R '
         'eye_iris_L eye_iris_R eye_lid_L eye_lid_R mouth_closed mouth_open_smile mouth_open_o '
         'brow_L brow_R hair_side_L hair_side_R hair_front eye_smile_L eye_smile_R mouth_soft_smile '
         'mouth_talk_a eye_hl_L eye_hl_R arm_L arm_R').split()
MOUTHS = 'closed angry flat wavy smirk soft_smile talk_a open_smile open_o'.split()
MODEL = {
    'assets/parts_meta.json', 'assets/motion_profile.json', 'assets/earring_hires/earring_joints.json',
    'assets/bg/room_04_desk_v4.png', 'assets/bg/desk_fg.png',
    'assets/face_hires/face_base_facemap.png',
    *(f'assets/parts/{i:02}_{name}.png' for i, name in enumerate(PARTS, 1)),
    *(f'assets/mouth_hires/mouth_{mouth}{suffix}.png' for mouth in MOUTHS for suffix in ('', '_lipmap')),
    *(f'assets/earring_hires/earring_{name}.png' for name in ('stud', 'link1', 'link2', 'link3')),
    *(f'assets/eye_hires/eye_caustic_{side}.png' for side in ('L', 'R')),
    *(f'assets/hair_hires/hair_{part}_hairmap.png' for part in ('front', 'back', 'side_L', 'side_R')),
    *(f'assets/body_hires/{part}_lightmap.png' for part in ('body_outfit', 'arm_L', 'arm_R')),
}
REQUIRED = MODEL | FONTS | {'ray-v4.js'}


def bind(server, root, section):
    folder = root / FOLDER
    directory = folder.resolve(strict=True)
    if directory != root.resolve(strict=True) / FOLDER:
        raise SettingsError('INVALID_PROGRAM_AVATAR_ASSET')
    manifest = (directory/'manifest.json').read_bytes()
    digest = sha256(manifest).hexdigest()
    if digest != section.get('bundle_sha256'):
        raise SettingsError('PROGRAM_AVATAR_ASSET_CHANGED')
    files = json.loads(manifest)
    if not isinstance(files, dict) or files.keys() != REQUIRED:
        raise SettingsError('INVALID_PROGRAM_AVATAR_ASSET')
    scene = getattr(server, 'scene', None)
    live = bool(scene and scene.overlay.live)
    page = (f'<!doctype html><html data-live="{int(live)}"><meta charset="utf-8">'
            '<script type="module" src="/ray-v4.js"></script></html>')
    assets = {'/program-avatar': (page.encode(), 'text/html; charset=utf-8')}
    for name, expected in files.items():
        path = directory/name
        if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_size > 12_000_000:
            raise SettingsError('INVALID_PROGRAM_AVATAR_ASSET')
        data = path.read_bytes()
        if sha256(data).hexdigest() != expected:
            raise SettingsError('PROGRAM_AVATAR_ASSET_CHANGED')
        if name not in FONTS:
            mime = {'.js': 'application/javascript', '.json': 'application/octet-stream', '.png': 'image/png'}[path.suffix]
            assets['/'+name] = data, mime
    if scene is not None:
        from ravora.desk_v4 import DeskOverlay
        scene.overlay = DeskOverlay(directory, live=live, hours=scene.overlay.hours)
    server.program_model = assets
    server.avatar_manifest = dict(type='ray-v4', name='Ray v4', sha256=digest)


def controls(stage, clip, *, lead_frames=0):
    face, opening, form, rounded = ray_v2.controls(stage, clip, lead_frames=lead_frames)
    face['gaze'], face['state'] = ray_v3.acting(stage, clip)
    return face, opening, form, rounded

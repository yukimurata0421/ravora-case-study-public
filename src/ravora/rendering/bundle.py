"""固定したモデルのマニフェストを、ファイル単位で照合してから公開用データを返す。"""

import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Callable

from ravora.settings import SettingsError

INVALID = 'INVALID_PROGRAM_AVATAR_ASSET'
CHANGED = 'PROGRAM_AVATAR_ASSET_CHANGED'
MIME = {'.js': 'application/javascript', '.json': 'application/octet-stream', '.png': 'image/png'}


@dataclass(frozen=True)
class Bundle:
    directory: Path
    digest: str
    assets: dict[str, tuple[bytes, str]]


def _read(path: Path, limit: int) -> bytes:
    if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_size > limit:
        raise SettingsError(INVALID)
    return path.read_bytes()


def load_bundle(
    root: Path,
    folder: str,
    section: dict,
    page: bytes,
    *,
    accepts: Callable[[set[str]], bool],
    limit: int = 12_000_000,
) -> Bundle:
    directory = root.resolve(strict=True) / folder
    raw = _read(directory / 'manifest.json', 128_000)
    digest = sha256(raw).hexdigest()
    if digest != section.get('bundle_sha256'):
        raise SettingsError(CHANGED)
    try:
        files = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        raise SettingsError(INVALID) from exc
    if not isinstance(files, dict) or not accepts(set(files)):
        raise SettingsError(INVALID)
    assets = {'/program-avatar': (page, 'text/html; charset=utf-8')}
    for name, expected in files.items():
        path = directory / name
        if not path.is_relative_to(directory) or '..' in path.parts or Path(name).is_absolute():
            raise SettingsError(INVALID)
        data = _read(path, limit)
        if sha256(data).hexdigest() != expected:
            raise SettingsError(CHANGED)
        # 書体はサーバー側でのみ使用する。ブラウザーに渡す経路を作らない。
        if path.suffix == '.ttf':
            continue
        if path.suffix not in MIME:
            raise SettingsError(INVALID)
        assets['/' + name] = data, MIME[path.suffix]
    return Bundle(directory, digest, assets)

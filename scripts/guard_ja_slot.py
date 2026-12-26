"""日本語19時枠の起動・復旧だけを監督する。開始判断・排他・終了処理は従来の起動処理が所有する。"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from ravora.ja_delivery import supervise


def main(args):
    if tuple(args) not in {
        ('run', '--hour', '19', '--prepare-before-slot'),
        ('recover', '--hour', '19'),
        ('boot-recover', '--hour', '19'),
    }:
        raise ValueError('JA_SLOT_COMMAND_REQUIRED')
    return supervise([sys.executable, '-B', str(ROOT / 'scripts/twitch_schedule.py'), *args])


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

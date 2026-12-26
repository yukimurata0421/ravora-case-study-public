"""合成音声の収録データを配信の既定モデルで再生。評価用の画面には判定や台本を載せない。"""
import argparse
from contextlib import ExitStack
from pathlib import Path
import secrets
import subprocess
import tempfile
import threading
import tomllib

from cohost_review import recorded_frames
from ravora.avatar_rigs import RIGS
from ravora.developer_http import DeveloperHTTP
from ravora.live_avatar import ProgramAvatar, bind_program_avatar
from ravora.live_http import LiveHandler
from ravora.live_media import Scene, ProgramWriter
from ravora.ray_v2 import controls


def render(root, stems, output):
    project = Path(__file__).resolve().parents[1]
    cfg = tomllib.loads((project/'examples/studio-nvenc.toml').read_text())
    if (not all(s.isidentifier() for s in stems) or root.resolve().is_relative_to(project)
            or output.resolve().is_relative_to(project)):
        raise ValueError('Use simple case IDs and paths outside the checkout')
    if output.exists():
        raise FileExistsError(output)
    with tempfile.TemporaryDirectory(dir=output.parent) as work:
        temp = Path(work)
        with ExitStack() as stack:
            scene = Scene(live=False, animated=True)
            server = DeveloperHTTP(None, secrets.token_urlsafe(32), 0, handler=LiveHandler)
            stack.callback(server.server_close)
            server.scene = scene
            bind_program_avatar(server, project, cfg)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            stack.callback(server.shutdown)
            scene.avatar = ProgramAvatar(server.server_port, temp)
            stack.callback(scene.avatar.close)
            if scene.avatar.renderer not in RIGS:
                raise ValueError('Ray rig required')
            writer = ProgramWriter(temp/'review.flv', scene, video_encoder='libx264')
            stack.callback(writer.close)
            for stem in stems:
                opened = spoken = frames = 0
                for stage, pcm, clip in recorded_frames(root, stem):
                    scene.clip = clip
                    if clip:
                        spoken += 1
                        opened += int(controls(stage, clip, lead_frames=scene.avatar.pose_lead)[1] > 0)
                    writer.write(stage, pcm)
                    frames += 1
                print(stem, frames, spoken, opened, flush=True)
                if spoken and not opened:
                    raise ValueError('発話中に口形変化がありません')
        subprocess.run(['ffmpeg','-nostdin','-n','-v','error','-i',str(temp/'review.flv'),
                        '-c','copy','-movflags','+faststart',str(output)], check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('stems', nargs='+')
    args = parser.parse_args()
    render(args.root, args.stems, args.output)

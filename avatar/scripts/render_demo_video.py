#!/usr/bin/env python3
"""Render an offline Ray v2 timeline over the program WebSocket into FFmpeg."""
import argparse
import base64
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import secrets
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import wave

from ravora.developer_http import DeveloperHTTP
from ravora.live_avatar import ProgramAvatar, bind_program_avatar
from ravora.live_media import FPS, Scene
from ravora.ray_preview import BUNDLE_SHA256, PreviewHandler

PRESETS = {"neutral", "soft_smile", "smile", "shy", "allure", "surprise", "troubled", "tease"}


def poses(data, audio):
    """Validate the two clocks before starting either child process."""
    frames = data["total_frames"]
    with wave.open(str(audio), "rb") as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (44100, 1, 2):
            raise ValueError("Expected 44.1 kHz mono 16-bit audio")
        if (data["fps"] != FPS or type(frames) is not int or frames < 1 or
                frames * wav.getframerate() != wav.getnframes() * FPS):
            raise ValueError("Audio and timeline duration differ")
    for key, low in (("mouth_open", 0), ("mouth_form", -1), ("mouth_o", 0)):
        values = data[key]
        if len(values) != frames or not all(low <= v <= 1 for v in values):
            raise ValueError(f"Invalid {key} track")
    events = {}
    for i, event in enumerate(data["events"]):
        start = event["frame"]
        if type(start) is not int or not 0 <= start < frames or start in events:
            raise ValueError("Invalid pose frame")
        pose = {name: event[name] for name in ("yaw", "pitch", "roll", "look_x", "look_y")}
        if (not all(-1 <= v <= 1 for v in pose.values()) or
                event["preset"] not in PRESETS or not 0 <= event["intensity"] <= 1):
            raise ValueError("Invalid pose")
        events[start] = dict(pose, preset=event["preset"], intensity=event["intensity"], phrase=i)
    if 0 not in events:
        raise ValueError("Need an initial pose")
    return events


@contextmanager
def browser(software):
    # Serve the verified, packaged model only. The input directory stays private.
    with ExitStack() as stack:
        server = DeveloperHTTP(None, secrets.token_urlsafe(32), 0, handler=PreviewHandler)
        stack.callback(server.server_close)
        server.scene = Scene(animated=True)
        bind_program_avatar(server, Path.cwd(), {"program_avatar": {
            "renderer": "ray-v2", "bundle_sha256": BUNDLE_SHA256}})
        thread = Thread(target=server.serve_forever)
        thread.start()
        stack.callback(thread.join)
        stack.callback(server.shutdown)
        profile = stack.enter_context(TemporaryDirectory())
        actor = ProgramAvatar(server.server_port, Path(profile), software=software)
        stack.callback(actor.close)
        yield actor


def render(directory, output, software=False):
    audio = directory / "demo_audio.wav"
    timeline = json.loads((directory / "timeline.json").read_text(encoding="utf-8"))
    events = poses(timeline, audio)
    if output.exists() or output.suffix.lower() != ".mp4":
        raise ValueError("Choose a new MP4 output path")
    with TemporaryDirectory(dir=output.parent) as work, browser(software) as actor:
        movie = Path(work) / "preview.mp4"
        command = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "image2pipe", "-vcodec", "mjpeg", "-framerate", str(FPS), "-i", "pipe:0",
            "-i", str(audio.resolve()), "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "libx264", "-preset", "veryfast", "-threads", "2", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(movie),
        ]
        pose = events[0]
        with subprocess.Popen(command, stdin=subprocess.PIPE) as encoder:
            with encoder.stdin as pipe:
                for i in range(timeline["total_frames"]):
                    pose = events.get(i, pose)
                    args = [i, FPS, pose, timeline["mouth_open"][i],
                            timeline["mouth_form"][i], timeline["mouth_o"][i]]
                    # Chromium returns one JPEG per clock tick. Wait for the pipe
                    # before requesting another frame, even on a slow CPU.
                    payload = json.dumps(args, allow_nan=False)
                    packet = actor.evaluate("window.programAvatar.then(a=>a.draw(..." + payload + "))")
                    pipe.write(base64.b64decode(packet, validate=True))
            if encoder.wait():
                raise subprocess.CalledProcessError(encoder.returncode, command)
        output.hardlink_to(movie)
    return timeline["total_frames"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Folder made by build_demo_audio.py")
    parser.add_argument("output", type=Path)
    parser.add_argument("--software", action="store_true", help="Use Chromium's software WebGL")
    args = parser.parse_args()
    count = render(args.directory, args.output, args.software)
    print(f"Rendered {count} frames at {FPS} fps")


if __name__ == "__main__":
    main()

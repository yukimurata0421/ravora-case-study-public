"""Run the same animated canvas as the conversation console, independent of operator tabs."""
import base64
from bisect import bisect_right
from hashlib import sha256
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from urllib.request import urlopen

import av
from PIL import Image
import numpy as np
import websocket

from ravora.avatar_rigs import RIGS, ROOM_RIGS
from ravora.live_media import FPS, RATE, SAMPLES, Stage
from ravora.settings import SettingsError


def _rig(renderer):
    if renderer == 'ray-v4':
        from ravora import ray_v4
        return ray_v4
    if renderer == 'ray-v3':
        from ravora import ray_v3
        return ray_v3
    from ravora import ray_v2
    return ray_v2


def bind_program_avatar(server, root, config):
    """Load only the selected model's pinned public assets at startup."""
    section = config.get('program_avatar', {})
    if section.get('renderer') in RIGS:
        model_root = Path(__file__).resolve().parent if section['renderer'] == 'ray-v4' else root
        return _rig(section['renderer']).bind(server,model_root,section)
    if not section or section.get('renderer') == 'pngtuber':
        from ravora.pngtuber import pngtuber_binding
        server.avatar_assets, server.avatar_manifest = pngtuber_binding(root, config)
        return
    raise SettingsError('UNKNOWN_PROGRAM_AVATAR')


_WINDOW = np.hanning(SAMPLES)
# At 48 kHz / 30 fps each FFT bin covers 30 Hz.
_VOWEL_BAND = slice(650 * SAMPLES // RATE + 1, 3400 * SAMPLES // RATE + 1)


def mouth_aperture(clip):
    """Estimate the jaw opening for the dry voice in the current playout frame."""
    if clip is None:
        return 0.
    samples = np.frombuffer(clip.pcm[clip.frame_start:clip.position], dtype='<i2')
    if not samples.size:
        return 0.  # The mixer can still be playing reverb.
    voice = samples.astype(np.float64) / 32768
    rms = np.sqrt(np.mean(voice ** 2))
    if rms < .009:
        return 0.
    spectrum = np.fft.rfft(voice * _WINDOW[:voice.size], n=SAMPLES)
    band = np.linalg.norm(spectrum[_VOWEL_BAND]) / SAMPLES
    # A voiced /m/ can be as loud as its adjacent vowels but carries little
    # formant energy in this band. Preserve that closure without chopping a held vowel.
    opening = min(1., max(0., (band/rms - .035) / .29)) * min(1., np.sqrt(rms/.20))
    if clip.plan:
        at = (clip.frame_start + samples.size) / (2 * RATE)  # middle sample
        index = bisect_right(clip.plan_times, at) - 1
        if index >= 0 and at < clip.plan[index]['end']:
            key = clip.plan[index]
            if key['shape'] == 'closed':
                return 0.
            opening = float(key.get('amount', 1.)) * (.35 + .65 * opening)
    return float(min(1., max(0., opening)))


def _decode_rgb(encoded):
    with Image.open(io.BytesIO(base64.b64decode(encoded, validate=True))) as image:
        return image.convert('RGB')


def _with_room(image, room):
    # 非同期描画で同じ絵を再利用しても紙と文字の動きを一致させる。
    if room is not None:
        if isinstance(image, av.VideoFrame):
            image.opaque = room
        else:
            image.info['ray_room'] = room
    return image


def _complete_desk(image):
    """V4 の固定画角で、顔や衣装の大きな描画抜けを合成前に検出する。"""
    if (image.width, image.height) != (1920, 1080):
        return False
    if isinstance(image, av.VideoFrame):
        # NV12 の輝度面だけを間引く。色変換や全画面コピーを送出経路に足さない。
        plane = image.planes[0]
        y = np.ndarray((image.height, image.width), dtype=np.uint8,
                       buffer=plane, strides=(plane.line_size, 1))[::8, ::8]
    else:
        y = np.asarray(image.resize((240, 135), Image.Resampling.NEAREST).convert('L'))

    # まばたき、口形、カメラの寄りで変わる単一点には依存しない。
    # 確認した欠けでは、顔または首から肩にかけて後ろ髪が露出した。
    return (np.mean(y[37:67, 52:109] > 175) > .15        # 顔
            and np.mean(y[75:96, 65:94] > 128) > .35    # 首と衣装
            and np.mean(y[18:45, 53:104] < 92) > .30    # 髪
            and np.mean(y[88:104, 37:52] > 158) > .22   # 画面左の肩
            and np.mean(y[96:113, 114:121] > 82) > .20)  # 画面右の袖


class BustPose:
    """All mouth crops belong to this exact head pose. Only playout picks the visible crop."""
    def __init__(self, data):
        self._load(_decode_rgb(data['image']), data['box'],
                   _decode_rgb(data['strip']) if data['box'] is not None else None)

    @classmethod
    def from_atlas(cls, frame, box):
        width, height = frame.size
        if (width, height) != (1080, 1240):
            raise ValueError('INVALID_BUST_ATLAS')
        strip = None
        if box is not None:
            x, y, right, bottom = box
            w, h = right - x, bottom - y
            if not (0 < 4*w <= width and 0 < h <= height-width):
                raise ValueError('INVALID_BUST_MOUTH_CROPS')
            strip = frame.crop((0, width, 4*w, width+h))
        pose = cls.__new__(cls)
        pose._load(frame.crop((0, 0, width, width)), box, strip)
        return pose

    def _load(self, image, box, strip):
        self.image = image
        self.level = None
        self.mouths = []
        if box is None:
            return
        box = tuple(box)
        w, h = box[2]-box[0], box[3]-box[1]
        if (not 0 <= box[0] < box[2] <= self.image.width or
                not 0 <= box[1] < box[3] <= self.image.height or strip.size != (4*w,h)):
            raise ValueError('INVALID_BUST_MOUTH_CROPS')
        self.xy = box[:2]
        self.mouths = [self.image.crop(box)] + [strip.crop((i*w,0,(i+1)*w,h)) for i in range(4)]

    def present(self, aperture):
        level = int(aperture * (len(self.mouths)-1) + .5) if self.mouths else 0
        if level == self.level:
            return None
        if self.mouths:
            self.image.paste(self.mouths[level], self.xy)
        self.level = level
        return self.image


class ProgramAvatar:
    def __init__(self, port, run_dir, *, software=False):
        self.resources = ExitStack()
        self.clip = None
        self.serial = 0
        self.condition = threading.Condition()
        self.closed = False
        self.pending = self.finished = self.worker = self.failure = None
        self.rendered = 0
        self.incomplete = 0
        self.pose = None
        self.pose_decoder = None
        self.video_poses = True
        self.pose_lead = 1
        self.gpu_decode = False
        try:
            binary = next((str(p) for p in (Path('/opt/google/chrome/chrome'),
                          Path('/snap/chromium/current/usr/lib/chromium-browser/chrome')) if p.is_file()),
                          shutil.which('chromium') or shutil.which('google-chrome'))
            if not binary:
                raise SettingsError('PROGRAM_AVATAR_CHROMIUM_REQUIRED')
            profile = self.resources.enter_context(tempfile.TemporaryDirectory(dir=run_dir))
            url = f'http://127.0.0.1:{port}/program-avatar'
            args = [binary, '--headless', '--no-first-run', '--disable-extensions', '--disable-sync',
                    '--disable-background-networking', '--disable-component-update', '--no-default-browser-check',
                    '--disable-dev-shm-usage', '--num-raster-threads=1', '--renderer-process-limit=2',
                    '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
                    '--remote-debugging-port=0', '--user-data-dir='+profile, url]
            env = {k:os.environ[k] for k in ('HOME','PATH','LANG','DISPLAY','XDG_RUNTIME_DIR') if k in os.environ}
            if software:
                args.extend(['--use-gl=angle','--use-angle=swiftshader','--enable-unsafe-swiftshader'])
            elif Path('/dev/nvidia0').exists():
                args.extend(['--enable-gpu', '--use-gl=angle', '--use-angle=gl-egl', '--ignore-gpu-blocklist'])
            proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, env=env, start_new_session=True)
            self.resources.callback(self._stop, proc)
            marker = Path(profile)/'DevToolsActivePort'
            deadline = time.monotonic()+45
            while time.monotonic() < deadline and proc.poll() is None:
                if marker.exists():
                    debug = marker.read_text().splitlines()
                    if debug:
                        with urlopen('http://127.0.0.1:'+debug[0]+'/json/list', timeout=2) as response:
                            tabs = json.load(response)
                        tab = next((t for t in tabs if t['type']=='page' and t['url']==url), None)
                        if tab:
                            break
                time.sleep(.05)
            else:
                raise SettingsError('PROGRAM_AVATAR_BROWSER_START_FAILED')
            self.socket = websocket.create_connection(tab['webSocketDebuggerUrl'], suppress_origin=True, skip_utf8_validation=True, timeout=20)
            self.resources.callback(self.socket.close)
            while time.monotonic() < deadline:
                self.renderer = self.evaluate('window.programAvatar?.then(a=>a.renderer)')
                if self.renderer in ('rig','sprites','psd2live',*RIGS):
                    break
                time.sleep(.05)
            else:
                raise SettingsError('PROGRAM_AVATAR_NOT_READY')
            self.finished = self.draw(0, Stage(), None, None)
            if self.renderer == 'ray-v4' and not _complete_desk(self.finished):
                raise SettingsError('PROGRAM_AVATAR_INCOMPLETE')
            self.worker = threading.Thread(target=self._run, name='ray-avatar', daemon=True)
            self.worker.start()
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _stop(proc):
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()

    def evaluate(self, expression):
        self.serial += 1
        self.socket.send(json.dumps({'id':self.serial, 'method':'Runtime.evaluate',
            'params':{'expression':expression, 'awaitPromise':True, 'returnByValue':True}}))
        while True:
            reply = json.loads(self.socket.recv())
            if reply.get('id') == self.serial:
                result = reply.get('result', {})
                if 'error' in reply or 'exceptionDetails' in result:
                    raise SettingsError('PROGRAM_AVATAR_DRAW_FAILED')
                return result['result'].get('value')

    def render(self, frame, stage, clip, shot=None):
        clip = clip if stage.speaker == 'Ray' else None
        elapsed = clip.frame_start / (2*RATE) if clip else None
        bust = self.renderer == 'psd2live'
        aperture = mouth_aperture(clip) if bust else 0.
        if self.renderer in RIGS:
            view = dict(shot=shot) if self.renderer == 'ray-v3' else {}
            aperture = _rig(self.renderer).controls(stage,clip,lead_frames=self.pose_lead,**view)
            clip = None
        with self.condition:
            if self.failure:
                raise self.failure
            # Never build a backlog of poses or let GPU readback delay the AAC clock.
            self.pending = (frame, stage, None if bust else clip, elapsed, aperture)
            self.condition.notify()
            result, self.finished = self.finished, None
        if bust:
            if result is not None:
                self.pose = result
            return self.pose.present(aperture) if self.pose else None
        return result

    def _run(self):
        try:
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.closed or self.pending is not None)
                    if self.closed:
                        return
                    request, self.pending = self.pending, None
                image = self.draw(*request, pipelined=True)
                if image is None:
                    continue
                if self.renderer == 'ray-v4' and not _complete_desk(image):
                    # 復号は進める。Scene は直前の正常な絵に新しい字幕を合成する。
                    self.incomplete += 1
                    if self.incomplete == 1 or self.incomplete % 30 == 0:
                        print(f'RAY_V4_INCOMPLETE frame={request[0]} total={self.incomplete}', flush=True)
                    continue
                with self.condition:
                    self.finished = image
                    self.rendered += 1
        except Exception:
            with self.condition:
                self.failure = SettingsError('PROGRAM_AVATAR_DRAW_FAILED')

    def draw(self, frame, stage, clip, elapsed, aperture=0., *, pipelined=False):
        if self.renderer in RIGS:
            values = aperture or _rig(self.renderer).controls(stage,clip)
            args = json.dumps([frame,FPS,*values,pipelined and self.video_poses],allow_nan=False)
            data = self.evaluate('window.programAvatar.then(a=>a.draw(...'+args+'))')
            room = None
            if self.renderer in ROOM_RIGS and isinstance(data, dict):
                room = data.get('room')
                data = data.get('jpeg', data)
            if self.renderer in ROOM_RIGS and pipelined and self.video_poses:
                # 部屋全体を描く場合、初回は圧縮を開始し、次の呼び出しでその絵が届く。
                # 番組側の受け渡しと合わせ、確保済みの音声内だけ2枚先を読む。
                if data is None:
                    self.pose_lead = 2
                    return None
                if isinstance(data, str):
                    self.video_poses = False
                    self.pose_lead = 1
                    self.pose_decoder = None
            if isinstance(data,str):
                return _with_room(_decode_rgb(data), room)
            try:
                packet = base64.b64decode(data['packet'],validate=True)
                if self.pose_decoder is None and self.gpu_decode:
                    # Only the first packet is guaranteed to be independently decodable.
                    # Never reset the browser's prediction chain during a compositor swap.
                    try:
                        from av.codec.hwaccel import HWAccel
                        decoder = av.CodecContext.create('h264','r', hwaccel=HWAccel(
                            'cuda', allow_software_fallback=False))
                        decoder.thread_count = 1
                        decoded, = decoder.decode(av.Packet(packet))
                        if not decoder.is_hwaccel or decoded.format.name != 'nv12':
                            raise ValueError('NVDEC_FORMAT')
                        self.pose_decoder = decoder
                        print('JA_VIDEO_NVDEC active', flush=True)
                        return _with_room(decoded, room)
                    except (ImportError, av.FFmpegError, RuntimeError, ValueError, TypeError) as exc:
                        self.gpu_decode = False
                        print('JA_VIDEO_NVDEC_FALLBACK', type(exc).__name__, flush=True)
                if self.pose_decoder is None:
                    self.pose_decoder = av.CodecContext.create('h264','r')
                    self.pose_decoder.thread_count = 1
                decoded, = self.pose_decoder.decode(av.Packet(packet))
                if self.gpu_decode and decoded.format.name == 'nv12':
                    return _with_room(decoded, room)
                rgba = decoded.reformat(format='rgba')
                plane = rgba.planes[0]
                image = Image.frombuffer('RGBA',(rgba.width,rgba.height),plane,'raw','RGBA',plane.line_size,1)
                return _with_room(image, room)
            except (av.FFmpegError,ValueError):
                self.video_poses = False
                self.pose_lead = 1
                self.pose_decoder = None
                return self.draw(frame,stage,clip,elapsed,aperture)
        if self.renderer == 'psd2live':
            args = json.dumps([frame, stage.expression, stage.motion, aperture])
            method = 'nextPose' if pipelined and self.video_poses else 'pose'
            data = self.evaluate(f'window.programAvatar.then(a=>a.{method}(...{args}))')
            if data is None:
                return None
            if 'packet' not in data:
                return BustPose(data)
            try:
                if self.pose_decoder is None:
                    self.pose_decoder = av.CodecContext.create('h264', 'r')
                    self.pose_decoder.thread_count = 1
                frames = self.pose_decoder.decode(av.Packet(base64.b64decode(data['packet'], validate=True)))
                decoded, = frames
                # Own RGB pixels before extracting the jaw crops. A borrowed RGBA
                # plane can leave short dark lines at the border after reuse.
                return BustPose.from_atlas(decoded.to_image(), data['box'])
            except (av.FFmpegError, ValueError):
                # A fresh JPEG is independent of any lost reference frame.
                self.video_poses = False
                self.pose_decoder = None
                return BustPose(self.evaluate(f'window.programAvatar.then(a=>a.pose(...{args}))'))
        pcm = None
        if clip is not None and clip is not self.clip:
            samples = np.frombuffer(clip.pcm, dtype='<i2')[::2]
            pcm = base64.b64encode(samples.tobytes()).decode('ascii')
        args = json.dumps([frame/FPS, elapsed, stage.expression, stage.motion, pcm])
        data = self.evaluate('window.programAvatar.then(a=>a.draw(...'+args+'))')
        self.clip = clip
        return _decode_rgb(data)

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
        if self.worker:
            self.worker.join()
        self.resources.close()

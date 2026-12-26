"""Local, pre-mixed movies on the scheduled studio's existing 30 fps clock."""
from contextlib import closing
from hashlib import sha256
import io
from pathlib import Path

import av

from ravora import live_media
from ravora.live_media import FPS, RATE, SAMPLES


def _frames(directory, spec):
    name = spec['file']
    if not isinstance(name, str) or Path(name).name != name or not name.endswith('.mp4'):
        raise ValueError('INVALID_OPENING_FILENAME')
    # Hold the verified bytes, so a file replacement cannot change the clip mid-show.
    data = (directory / name).read_bytes()
    if sha256(data).hexdigest() != spec['sha256']:
        raise ValueError('OPENING_FILE_CHANGED')
    with av.open(io.BytesIO(data), format='mov') as source:
        video, = source.streams.video
        audio, = source.streams.audio
        if (video.name != 'h264' or (video.width, video.height) != live_media.SIZE or video.average_rate != FPS
                or not video.frames or video.start_time != 0 or audio.start_time != 0
                or audio.name != 'aac' or audio.rate != RATE or audio.layout.name != 'stereo'):
            raise ValueError('INVALID_OPENING_FORMAT')
        converter = av.AudioResampler(format='s16', layout='stereo', rate=RATE, threads=1)
        pcm = bytearray()
        for frame in source.decode(audio=0):
            if frame.is_corrupt:
                raise ValueError('INVALID_OPENING_AUDIO')
            for block in converter.resample(frame):
                pcm.extend(block.to_ndarray().tobytes())
        for block in converter.resample(None):
            pcm.extend(block.to_ndarray().tobytes())
        count = video.frames

    # The master has 703 pictures and another 800 stereo samples after picture 703.
    stride = SAMPLES * 4
    if not pcm or abs(len(pcm) - count * stride) > stride:
        raise ValueError('OPENING_DURATION_MISMATCH')
    total = max(count, (len(pcm) + stride - 1) // stride)
    pcm.extend(bytes(total * stride - len(pcm)))
    with av.open(io.BytesIO(data), format='mov') as source:
        # Decode the next H.264 picture while converting this one from full range to BT.709.
        video = source.streams.video[0]
        video.codec_context.thread_count = 2
        video.thread_type = 'AUTO'
        convert = av.video.reformatter.VideoReformatter()
        decoded = 0
        for picture in source.decode(video=0):
            if decoded >= count or picture.pts * picture.time_base * FPS != decoded or picture.is_corrupt:
                raise ValueError('INVALID_OPENING_FRAME')
            frame = convert.reformat(picture, format='yuv420p', dst_color_range='MPEG',
                                     dst_colorspace='ITU709', threads=2)
            frame.pict_type = av.video.frame.PictureType.NONE
            yield frame, memoryview(pcm)[decoded * stride:(decoded + 1) * stride]
            decoded += 1
        if decoded != count:
            raise ValueError('INCOMPLETE_OPENING_VIDEO')
        if total > count:
            yield frame, memoryview(pcm)[count * stride:]


class Opening:
    """Prepare before publishing. Only source failures can fall through to the show."""

    def __init__(self, stack, root, config):
        self.clips = []
        self.status = {}
        # Prepare the master first. Only add the optional waiting room if the master is ready.
        for key in ('ja_opening', 'ja_waiting'):
            if key not in config:
                continue
            frames = stack.enter_context(closing(_frames(root / 'resources/opening', config[key])))
            self.status[key] = {'state': 'preparing', 'frames': 0}
            first = self._read(key, frames)
            if first is None:
                if key == 'ja_opening':
                    break
                continue
            self.status[key]['state'] = 'ready'
            self.clips.append((key, frames, first))

    def _read(self, key, frames):
        try:
            return next(frames)
        except StopIteration:
            state = 'encoded'
        except (OSError, ValueError, TypeError, KeyError, av.error.FFmpegError) as exc:
            state = 'skipped' if not self.status[key]['frames'] else 'interrupted'
            reason = str(exc)
            self.status[key]['error'] = (reason if reason.startswith(('OPENING_', 'INVALID_OPENING_', 'INCOMPLETE_OPENING_'))
                                         else type(exc).__name__)
        self.status[key]['state'] = state
        return None

    def write_next(self, writer):
        while self.clips:
            key, frames, first = self.clips[-1]
            item = first or self._read(key, frames)
            report = self.status[key]
            if item is None:
                self.clips.pop()
                print('RAY_MOVIE', key, report, flush=True)
                continue
            if first:
                self.clips[-1] = key, frames, None
                print('RAY_MOVIE', key, 'start', writer.frames, flush=True)
            writer.write_movie(*item)
            report['frames'] += 1
            report['state'] = 'playing'
            return True
        return False


def prepare_opening(stack, root, config, scheduled, *, restarting, fresh):
    if (getattr(scheduled, 'arm', None) == 'ja-19' and not restarting and not fresh
            and 'ja_opening' in config):
        return Opening(stack, root, config)
    return None

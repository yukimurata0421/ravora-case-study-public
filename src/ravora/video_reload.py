"""日本語19時枠の描画だけをフレーム境界で更新する。音声時計、NVENC、送信先は維持する。"""
from concurrent.futures import ThreadPoolExecutor
import time
from types import SimpleNamespace

from PIL import Image

from ravora.live_media import FPS, Stage


def _warm(factory):
    device = factory()
    try:
        # Compile and run the kernel before putting it on the playout thread.
        desk = SimpleNamespace(_base=Image.new('RGB', (1920,1080)), _panel=None,
                               _desk_key=None, _caption_key=None, _cards=())
        frame = device.render(desk, Stage(), Image.new('RGBA', (1080,1080), 'white'), 0, 1.04)
        luma = memoryview(frame.planes[0])
        if luma[0] != 16 or luma[540*1920+400] != 235:
            raise ValueError('VIDEO_SELF_TEST_FAILED')
        return device
    except BaseException:
        device.close()
        raise


def _release(device):
    if device is not None:
        try:
            device.close()
        except Exception as exc:
            print('JA_VIDEO_CLEANUP_FAILED', type(exc).__name__, flush=True)


class Video:
    """One owner (the writer). Background work never touches the active scene."""

    def __init__(self):
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ray-video')
        self.device = self.pending = self.previous = None
        self.revision = self.requested = self.previous_revision = None
        self.next_tick = self._announced = None
        self.last_tick = None
        self.frames = self.failures = 0

    def request(self, factory, revision):
        if self.pending is not None:
            raise RuntimeError('JA_VIDEO_RELOAD_BUSY')
        self.requested = revision
        self.pending = self.worker.submit(_warm, factory) if factory else self.worker.submit(lambda: None)

    def begin_frame(self):
        changed = False
        if self.pending is not None and self.pending.done():
            task, self.pending = self.pending, None
            try:
                candidate = task.result()
            except Exception as exc:
                self.failures += 1
                print('JA_VIDEO_RELOAD_FAILED', type(exc).__name__, flush=True)
            else:
                if self.previous is not None:
                    self.worker.submit(_release, self.previous)
                self.previous, self.previous_revision = self.device, self.revision
                self.device, self.revision = candidate, self.requested
                self._announced = None
                changed = True
                if candidate is None:
                    self.worker.submit(_release, self.previous)
                    self.previous = None
                    print('JA_VIDEO_CPU active', flush=True)
        # Preserve the audio clock over short scheduling/texture upload stalls.
        # A 100 ms stall used to move every subsequent deadline by a frame.
        # Recover at up to 5% over real time, retaining at most one second of
        # debt. Never turn an old publisher's accumulated lag into a burst.
        if self.device is not None or self.next_tick is not None:
            now = time.monotonic()
            planned = self.next_tick if self.next_tick is not None else now
            due = planned
            if self.next_tick is not None and self.last_tick is not None:
                due = max(planned, self.last_tick + 1/(1.05*FPS))
            if due > now:
                time.sleep(due - now)
                now = time.monotonic()
            self.last_tick = now
            self.next_tick = max(planned, now-1) + 1/FPS
        return changed

    def render(self, desk, stage, portrait, tick, zoom):
        if self.device is None:
            return None
        try:
            frame = self.device.render(desk, stage, portrait, tick, zoom)
        except Exception as exc:
            self.failures += 1
            self.worker.submit(_release, self.device)
            self.device, self.revision = self.previous, self.previous_revision
            self.previous = None
            print('JA_VIDEO_FRAME_FAILED', type(exc).__name__, 'rollback=' + str(self.revision), flush=True)
            # Compose this very frame on the CPU, with the already advanced pose and zoom.
            return None
        if self.revision != self._announced:
            self.worker.submit(_release, self.previous)
            self.previous = None
            self._announced = self.revision
            print(f'JA_VIDEO_GPU active revision={self.revision} device={self.device.device} tick={tick}', flush=True)
        self.frames += 1
        return frame

    def close(self):
        self.worker.shutdown(wait=True)
        if self.pending is not None:
            try:
                _release(self.pending.result())
            except Exception:
                pass
        _release(self.device)
        _release(self.previous)
        self.device = self.pending = self.previous = None

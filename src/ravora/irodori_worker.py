"""同期ワーカーの通知を同じ依頼の会話にだけ届ける。GPU用パッケージは不要。"""
import asyncio
from threading import Event


class StudioWorker:
    """render(text, acting, publish) を直列に実行し、publish(モノラル PCM16) を逐次転送する。"""

    def __init__(self, render, *, sample_rate=24000):
        if sample_rate not in (24000, 48000):
            raise ValueError('INVALID_IRODORI_RATE')
        self.sample_rate = sample_rate
        self.render = render
        self._lock = asyncio.Lock()
        self._active = set()

    @classmethod
    def for_console(cls):
        from functools import partial
        from ravora.irodori_protocol import CONSOLE_RATE, render
        return cls(partial(render, rate=CONSOLE_RATE), sample_rate=CONSOLE_RATE)

    async def stream_styled(self, text, acting):
        # 30秒上限により、消費側がキャンセルしてもキューの総量は有限。
        packets = asyncio.Queue()
        loop = asyncio.get_running_loop()
        dropped = Event()

        def render():
            size = 0

            def publish(data):
                nonlocal size
                size += len(data)
                if not data or len(data) % 2 or size > 30 * 2 * self.sample_rate:
                    raise ValueError('INVALID_IRODORI_PACKET')
                if not dropped.is_set():
                    loop.call_soon_threadsafe(packets.put_nowait, bytes(data))

            self.render(text, acting, publish)
            if not size:
                raise ValueError('EMPTY_IRODORI_RESPONSE')

        async def produce():
            try:
                # 発話が失効しても実行中のワーカーの応答を読み切る。
                # 待ち行列のまま失効した発話は合成しない。
                async with self._lock:
                    if not dropped.is_set():
                        await asyncio.to_thread(render)
            except Exception as exc:
                loop.call_soon(packets.put_nowait, exc)
            finally:
                # to_thread が同期的に完了した場合にも、送信済みの PCM 通知を追い越さない。
                loop.call_soon(packets.put_nowait, None)

        job = asyncio.create_task(produce())
        self._active.add(job)
        job.add_done_callback(self._active.discard)
        try:
            while True:
                item = await packets.get()
                if item is None:
                    return
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            dropped.set()

    async def drain(self):
        if self._active:
            await asyncio.gather(*self._active)

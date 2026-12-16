"""録音専用のループバック画面。既存の開発者画面の認証とOrigin検査を利用。"""
import secrets
import threading
import time

from record_cohost import (ROOT, TAKES, RATE, capture, inspect, latest, pcm_wave, save)
from ravora.developer_http import DeveloperHTTP, Handler, RequestError


class Studio:
    def __init__(self, root, source=capture, *, device=None):
        self.device = device
        self.root = root
        self.source = source
        self.lock = threading.Lock()
        self.worker = None
        self.index = next((i for i in range(len(TAKES)) if not latest(root, i)), 0)
        self.lease = self.deadline = 0.
        self.reset()

    def reset(self):
        self.state = 'idle'
        self.take = ''
        self.raw = b''
        self.stats = {}
        self.error = ''
        self.action = ''
        self.seconds, self.peak = 0, -100

    def record(self):
        def action():
            with self.lock:
                if time.monotonic() >= self.lease:
                    return 'cancel'
                return self.action

        def progress(seconds, peak):
            with self.lock:
                self.state = 'recording'
                self.seconds, self.peak = seconds, peak
        try:
            raw = self.source(self.device, TAKES[self.index][3], action, progress)
            stats = inspect(raw, self.index) if raw else {}
        except Exception as exc:
            with self.lock:
                self.reset()
                self.error = '録音が短すぎます。' if str(exc)=='TOO_SHORT' else 'マイクを確認して録り直してください。'
            return
        with self.lock:
            if not raw or self.action == 'cancel' or time.monotonic() >= self.lease:
                self.reset()
            else:
                self.state, self.raw, self.stats = 'review', raw, stats

    def close(self):
        with self.lock:
            self.action = 'cancel'
            worker = self.worker
        if worker:
            worker.join(timeout=5)

    def command(self, cmd, index, take):
        if type(index) is not int or not 0 <= index < len(TAKES) or not isinstance(take, str):
            raise RequestError('BAD_ITEM')
        with self.lock:
            if cmd == 'start':
                if self.state != 'idle' or (self.worker and self.worker.is_alive()):
                    raise RequestError('BUSY', 409)
                self.reset()
                self.index = index
                self.take = secrets.token_hex(16)
                self.lease = time.monotonic() + 3
                self.state = 'starting'
                self.worker = threading.Thread(target=self.record, daemon=True)
                self.worker.start()
            elif cmd != 'status' and (not self.take or take != self.take or index != self.index):
                raise RequestError('STALE_TAKE', 409)
            elif cmd == 'status':
                if take == self.take and time.monotonic() < self.lease:
                    self.lease = time.monotonic() + 3
            elif cmd in ('stop','cancel') and self.state in ('recording','starting'):
                self.action = cmd
            elif cmd == 'audio' and self.state == 'review':
                return pcm_wave(self.raw, RATE)
            elif cmd in ('save','discard') and self.state == 'review':
                if cmd == 'save':
                    save(self.root, index, self.raw, device=self.device)
                    self.index = next((i for i in range(index+1,len(TAKES)) if not latest(self.root,i)),
                                      next((i for i in range(len(TAKES)) if not latest(self.root,i)),index))
                self.reset()
            else:
                raise RequestError('INVALID_STATE', 409)
            return dict(state=self.state, take=self.take, index=self.index, items=TAKES,
                        seconds=self.seconds, peak=self.peak, stats=self.stats, error=self.error,
                        saved=[bool(latest(self.root,i)) for i in range(len(TAKES))])


class RecordingHandler(Handler):
    def get(self):
        self.guard(api=False)
        assets = {'/':('html','text/html'),'/record.js':('js','text/javascript'),'/record.css':('css','text/css')}
        if self.path not in assets:
            raise RequestError('NOT_FOUND',404)
        ext, mime = assets[self.path]
        body = (ROOT / 'scripts' / 'recorder' / ('record.'+ext)).read_bytes()
        self.reply(200, body, mime+'; charset=utf-8')

    def post(self):
        self.guard()
        if self.path != '/record':
            raise RequestError('NOT_FOUND',404)
        obj = self.object({'cmd','index','take'})
        result = self.server.session.command(**obj)
        if isinstance(result,bytes):
            self.reply(200,result,'audio/wav')
        else:
            self.reply(200,result)


def serve(root, port, device):
    secret = secrets.token_urlsafe(32)
    studio = Studio(root, device=device)
    with DeveloperHTTP(studio, secret, port, handler=RecordingHandler) as server:
        print(f'録音専用画面を開いてください。URLは非公開です。終了は Ctrl+C。\nhttp://127.0.0.1:{server.server_port}/#{secret}', flush=True)
        try:
            server.serve_forever()
        finally:
            studio.close()

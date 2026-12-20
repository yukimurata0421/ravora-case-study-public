"""Render an offline example with the packaged Ray artwork and the program compositor."""
import argparse
from contextlib import ExitStack
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Thread

from ravora.article_reading import OnAirTopic
from ravora.developer_http import DeveloperHTTP, RequestError
from ravora.live_avatar import ProgramAvatar, bind_program_avatar
from ravora.live_http import LiveHandler
from ravora.live_media import Scene, Stage
from ravora.live_overlay import ChatLine

BUNDLE_SHA256 = '09c7d9309fd759eab75d4867d1a285132d4632ed1f787bdadf9f7dfab51c5d9f'


class PreviewHandler(LiveHandler):
    def get(self):
        if self.path not in self.server.program_model and self.path != '/avatar-background.jpg':
            raise RequestError('NOT_FOUND', 404)
        super().get()

    def post(self):
        raise RequestError('METHOD_NOT_ALLOWED', 405)


V3_SHA256 = '9c325054a5d75e3ece8c17dc2cb6b05d52852a69429da97cd96e155ccea91a00'


def preview(*, room=False):
    topic = OnAirTopic('週末の夜行列車、どこまで行きたい？', 'サンプル記事', '', '', '', '',
                       'discussion', 1, 0, '', '', section='view', desk_note='移動中に眠れたら、朝の時間が増えるね')
    stage = Stage('Ray', '私なら、朝いちばんに港の市場で朝ごはんを食べたいな。',
                  language='ja', expression='joy', mood=(.72, .18, .03), current_topic=topic,
                  chat=(ChatLine('sora', '車窓から海が見たい！'), ChatLine('haru', '夜行列車、憧れるなあ')))
    with ExitStack() as stack:
        server = DeveloperHTTP(None, secrets.token_urlsafe(32), 0, handler=PreviewHandler)
        stack.callback(server.server_close)
        server.scene = Scene(animated=True)
        bind_program_avatar(server, Path.cwd(), {'program_avatar': {
            'renderer': 'ray-v3' if room else 'ray-v2',
            'bundle_sha256': V3_SHA256 if room else BUNDLE_SHA256}})
        thread = Thread(target=server.serve_forever)
        thread.start()
        stack.callback(thread.join)
        stack.callback(server.shutdown)
        root = stack.enter_context(TemporaryDirectory())
        avatar = ProgramAvatar(server.server_port, Path(root), software=room)
        stack.callback(avatar.close)
        print(avatar.evaluate('window.programAvatar.then(a=>a.gpu)'))
        for frame in range(1, 20, 3):
            portrait = avatar.draw(frame, stage, None, None)
        return server.scene.overlay.compose(stage, portrait, tick=frame)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='New PNG file')
    parser.add_argument('--room', action='store_true', help='Render the Ray v3 room using software WebGL')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Choose a new output path.')
    image = preview(room=args.room)
    with args.output.open('xb') as output:
        image.save(output, format='PNG')


if __name__ == '__main__':
    main()

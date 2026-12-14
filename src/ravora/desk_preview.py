"""Preview Japanese participation segments with a simulated clock and local decisions."""
import argparse
import math
from datetime import date, datetime, time
from pathlib import Path

from ravora.desk_bank import ALIASES, FEATURES, lineup
from ravora.desk_show import DeskShow
from ravora.desk_tier import seconds as estimated_seconds
from ravora.twitch_schedule import JST
from ravora.world_sources import key


def preview(mode, seconds, comments, cards, *, day=None, trends=()):
    now = 0
    start = int(datetime.combine(day or datetime.now(JST).date(), time(19), JST).timestamp())
    terms = {key(term) for term in trends}
    hot = {ALIASES[t] for t in terms if t in ALIASES}
    features = {FEATURES[t] for t in terms if t in FEATURES}
    _, selected = lineup(start, mode, hot, features=features)
    print(f'試写用データ　対象ジャンル {len(hot)}件、特集 {len(features)}件')
    show = DeskShow(mode, start, start+seconds, clock=lambda: start+now, selected=selected)
    if cards:
        from ravora.live_overlay import Overlay
        cards.mkdir(parents=True, exist_ok=False)
        overlay = Overlay(animated=True)
    total = boards = cases = appeals = ordinary = 0
    turn = None
    for now in range(seconds):
        message = comments.get(now)
        if turn and now == stamp_at:
            show.announce(turn, str(began))
            if turn.announced:
                view = show.snapshot(turn)
                total += 1
                cases += int(turn.cue.kind == 'judge')
                appeals += int(turn.cue.kind == 'appeal')
                boards += int(not turn.cue.judge and not turn.cue.before and turn.cue.kind != 'add' and not show.remaining)
                print(f'{now//60:02}:{now%60:02}  {view.title}  {view.item}  {view.result}')
                print('  ' + ' '.join(line.speech for line in lines))
                if cards:
                    overlay._show_card(view).save(cards / f'{now:04}-{turn.cue.kind}.png')
        if turn and (now >= done_at or message):
            show.finish(turn, now >= done_at)
            turn = None
        if turn:
            continue
        show.sync()
        if message:
            turn = show.viewer(dict(source='twitch', viewer='sample', comment=message))
            if not turn:
                ordinary += 1
                show.begin(None)
                print(f'{now:04} 企画外のコメント')
                continue
        else:
            opening = show.offer()
            if not opening:
                continue
            turn = opening.desk_turn
        show.begin(turn)
        lines = list(turn.outputs(None, {}))
        # 予備原稿の概算で時計を進める。読み上げ中は次のお題を出さない。
        began = now
        durations = [estimated_seconds(line.speech) for line in lines]
        stamp_at = now + math.ceil(sum(durations[:turn.stamp_index+1]))
        done_at = now + math.ceil(sum(durations))
        if cards:
            overlay._show_card(show.snapshot(turn)).save(cards / f'{now:04}-pending.png')
    print(f'Announcements: {total}, completed boards: {boards}, initial verdicts: {cases}, '
          f'appeals: {appeals}, routed to chat: {ordinary}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('hybrid','judge','tier'), default='tier')
    parser.add_argument('--minutes', type=int, default=60, help='1 to 120 minutes')
    parser.add_argument('--date', type=date.fromisoformat, help='preview day (YYYY-MM-DD, defaults to today in Japan)')
    parser.add_argument('--trend', action='append', default=[], help='simulate a trend matching a curated keyword')
    parser.add_argument('--demo', action='store_true', help='simulate chat, a case and an appeal during tier mode')
    parser.add_argument('--chat', action='append', default=[], help='seconds=message for one fictional participant')
    parser.add_argument('--cards', type=Path, help='save cards in a new directory (requires youtube-live extras)')
    args = parser.parse_args()
    if not 1 <= args.minutes <= 120:
        parser.error('choose 1 to 120 minutes')
    comments = {}
    if args.demo:
        if args.mode != 'tier' or args.minutes < 3 or args.chat:
            parser.error('--demo needs tier mode, at least 3 minutes and no --chat')
        comments = {22: '昨日ポテチ2袋食べた', 31: '相談：昨日ポテチ2袋食べた',
                    68: 'でも今日は晴れだよ', 74: '控訴：昨日は疲れてた',
                    116: '控訴：もう一度', 142: '新しい靴を買ったよ'}
    for entry in args.chat:
        stamp, _, text = entry.partition('=')
        if not stamp.isdecimal() or not 0 <= int(stamp) < args.minutes*60 or not text or int(stamp) in comments:
            parser.error('use a unique second inside the preview for each --chat')
        comments[int(stamp)] = text
    preview(args.mode, args.minutes*60, comments, args.cards, day=args.date, trends=args.trend)


if __name__ == '__main__':
    main()

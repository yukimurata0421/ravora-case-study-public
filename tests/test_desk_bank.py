"""外部送信を伴わない取得失敗、翌日編成、送出後の反応集計の試験。"""
from collections import Counter
from contextlib import ExitStack
from datetime import datetime
from email.utils import formatdate
import json
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from ravora.database import Connection
from ravora.desk_bank import DAY, DB_NAME, GROUPS, History, catalog, lineup, plan
from ravora.desk_decision import VERDICTS, RANKS
from ravora.desk_show import DeskShow
from ravora.desk_sources import TTL, prepare
from ravora.twitch_schedule import JST, Slot


def rss(stamp, *names):
    date = formatdate(stamp, usegmt=True)
    items = ''.join(f'<item><title>{title}</title><pubDate>{date}</pubDate></item>' for title in names)
    return f'<rss><channel>{items}</channel></rss>'.encode()


def error(code, retry=None):
    return HTTPError('https://example.org', code, 'busy', {'Retry-After':retry} if retry else {}, None)


class BankTests(TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.start = int(datetime(2026,12,15,19,tzinfo=JST).timestamp())
        self.slot = Slot(self.start, 'ja-19')
        self.now = self.start-4*3600
        self.config = dict(desk_sources=dict(google=True, x=False),
                           world_topics=dict(enabled=True,x_monthly_cents=1))

    def load(self, get, *, x=False):
        return prepare(self.state,self.slot,'hybrid',self.config,env=self.state/'absent',preroll=x,
                       clock=lambda:self.now,get=get)

    def db(self):
        return Connection(self.state/DB_NAME,readonly=True)

    def test_429_floor_retry_after_and_no_repeat_on_restart(self):
        for retry, delay in [('30',1200), ('4800',4800), (formatdate(self.now+6000,usegmt=True),6000),
                             ('not a date',1200), ('9'*5000,253402300799)]:
            with self.subTest(retry=retry[:30]), tempfile.TemporaryDirectory() as temp:
                self.state = Path(temp)
                get = Mock(side_effect=error(429,retry))
                report = self.load(get)
                self.assertEqual((report['status'],report['due']),('http_429',self.now+delay))
                self.assertEqual(self.load(get)['bank'],'ready')
                self.assertEqual(get.call_count,1)

    def test_missing_gone_forbidden_and_redirects_do_not_loop(self):
        for code,delay in ((404,DAY),(410,DAY),(401,DAY),(403,DAY),(302,21600),(400,21600)):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as temp:
                self.state = Path(temp)
                get = Mock(side_effect=error(code))
                report = self.load(get)
                self.assertEqual((report['status'],report['due']),(f'http_{code}',self.now+delay))
                self.load(get)
                self.assertEqual(get.call_count,1)

    def test_transport_invalid_xml_503_recovery_and_reset(self):
        get = Mock(side_effect=[URLError('unreachable'), b'not xml', error(503), rss(self.now,'紅茶'), TimeoutError()])
        for delay in (1200,2400,4800,1200,1200):
            result = self.load(get)
            self.assertEqual(result['due'],self.now+delay)
            self.assertEqual(result['bank'],'ready')
            self.now += delay
        self.assertEqual(get.call_count,5)
        self.assertEqual(result['hits'],1)  # 直前の正常取得はまだ期限内

    def test_fresh_exact_terms_only_and_no_feed_text_in_deck(self):
        unsafe = 'https://trends.google.com/trending/rss'
        payload = rss(self.now,'#紅茶','紅茶','架空の人物','コンビニで事故','好きな曲を教えて','花粉')
        payload = payload.replace(b'<rss>', f'<rss xmlns:ht="{unsafe}">'.encode()).replace(
            '花粉</title>'.encode(), '花粉</title><ht:news_item><ht:news_item_title>花粉 事故</ht:news_item_title></ht:news_item>'.encode())
        result = self.load(Mock(return_value=payload))
        self.assertEqual(result['hits'],1)
        with self.db() as db:
            self.assertEqual(db.execute('select genre from signals').fetchall(),[('飲料',)])
            self.assertEqual(db.execute('select count(*) from topics').fetchone()[0],len(catalog()))
            self.assertNotIn('架空の人物',' '.join(db.iterdump()))
        self.assertIn(plan(self.state,self.start,'hybrid').themes[0][0],
                      {t.title for t in catalog() if t.group=='飲料'})
        plan(self.state,self.start,'hybrid',now=self.now+TTL)
        with self.db() as db:
            self.assertEqual(db.execute("SELECT MAX(freshness) FROM topics WHERE genre='飲料'").fetchone()[0],0)

    def test_expired_or_future_or_unavailable_safely_falls_back(self):
        for age in (TTL,-3600):
            with tempfile.TemporaryDirectory() as temp:
                self.state = Path(temp)
                self.assertEqual(self.load(Mock(return_value=rss(self.now-age,'紅茶')))['hits'],0)
        self.now = self.start
        get = Mock()
        self.assertEqual(self.load(get)['status'],'outside_window')
        get.assert_not_called()

    def test_x_requires_opt_in_and_reserves_through_world_topics(self):
        self.now = self.start-100
        limited = error(429,'7200')
        limited.headers['x-rate-limit-reset'] = str(self.now+7900)
        get = Mock(side_effect=limited)
        with patch.dict('os.environ',X_BEARER_TOKEN='fixture-only'):
            self.assertEqual(self.load(get,x=True)['status'],'disabled')
            self.config['desk_sources']['x'] = True
            self.config['world_topics']['enabled'] = False
            self.assertEqual(self.load(get,x=True)['status'],'held')
            self.config['world_topics']['enabled'] = True
            self.assertEqual(self.load(get,x=True)['due'],self.now+7900)
            self.load(get,x=True)
            self.slot = Slot(self.start+DAY,'ja-19')
            self.now += DAY
            self.assertEqual(self.load(get,x=True)['status'],'budget')
        self.assertEqual(get.call_count,1)
        with Connection(self.state/'world_topics.sqlite3') as db:
            self.assertEqual(db.execute("SELECT outcome,reserved FROM polls WHERE source='x' ORDER BY id").fetchall(),
                             [('http_429',10000), ('budget',0)])

    def test_independent_source_health_and_same_word_veto(self):
        self.config['desk_sources']['x'] = True
        self.load(Mock(side_effect=error(404)))
        self.now = self.start-110
        payload = json.dumps(dict(data=[dict(trend_name='花粉'),dict(trend_name='紅茶')])).encode()
        with patch.dict('os.environ',X_BEARER_TOKEN='fixture-only'):
            self.assertEqual(self.load(Mock(return_value=payload),x=True)['hits'],2)
        with Connection(self.state/'world_topics.sqlite3') as db:
            db.execute("UPDATE polls SET outcome='ok' WHERE source='google'")
            db.execute("INSERT INTO signals SELECT id,'花粉','花粉',1,0,started,'[]',1 FROM polls WHERE source='google'")
        self.assertEqual(self.load(Mock(),x=True)['hits'],1)

    def test_catalog_and_thirty_one_days_no_early_reruns(self):
        total = Counter(t.kind for t in catalog())
        self.assertGreaterEqual(total['tier'],100)
        self.assertGreaterEqual(total['judge'],500)
        self.assertEqual(len({t.title for t in catalog()}),len(catalog()))
        for t in catalog():
            self.assertIn(t.group,GROUPS)
            if t.kind=='tier':
                self.assertEqual(len({i for i,r,w in t.data[2] if r in RANKS and w}),10)
                self.assertTrue({'S','F'} <= {r for i,r,w in t.data[2]})
            else:
                self.assertIn(t.data[1],VERDICTS)
                self.assertLessEqual(len(t.title),80)
        last = {}
        for day in range(31):
            slot = self.start + day*DAY
            selected = plan(self.state,slot,'hybrid')
            self.assertEqual(selected.relaxed,())
            self.assertEqual((len(selected.themes),len(selected.cases)),(4,8))
            with Connection(self.state/DB_NAME) as db:
                for deck,days in ((selected.themes,14),(selected.cases,30)):
                    for title,*_ in deck:
                        self.assertGreaterEqual(day-last.get(title,-99), days)
                        last[title] = day
                        db.execute('INSERT INTO plays(slot,title) VALUES(?,?)',(slot,title))

    def test_judge_only_uses_oldest_after_exhaustion(self):
        past = [(t.title,self.start-2*DAY,1,0) for t in catalog() if t.kind=='judge']
        past[0] = (past[0][0],self.start-20*DAY,1,0)
        _, selected = lineup(self.start,'judge',plays=past)
        self.assertEqual(selected.cases[0][0],past[0][0])
        self.assertEqual(len(set(selected.relaxed)),144)

    def test_record_after_announcement_only_and_no_private_data(self):
        selected = plan(self.state,self.start,'hybrid')
        records = History(self.state/DB_NAME,self.start)
        show = DeskShow('hybrid',self.start,self.slot.end,selected=selected,records=records,clock=lambda:self.start)

        def play(turn):
            show.begin(turn)
            list(turn.outputs(None,{}))
            show.announce(turn,'synthetic')
            show.announce(turn,'synthetic')
            self.assertTrue(turn.announced)

        def comment(body):
            play(show.viewer(dict(source='twitch',comment=body,viewer='fixture-person')))

        with ExitStack() as stack:
            stack.callback(records.close)
            offer = show.offer().desk_turn
            show.begin(offer)
            list(offer.outputs(None,{}))
            with self.db() as db:
                self.assertEqual(db.execute('select count(*) from plays').fetchone()[0],0)
            play(offer)
            comment('それは絶対S')
            comment('それは絶対C')
            comment('テスト菓子も入れて')
            comment('相談：お気に入りの本を買った')
            self.assertIsNone(show.viewer(dict(source='twitch',comment='でも疲れていた',viewer='fixture-person')))
            comment('控訴：でも疲れていた')
        with self.db() as db:
            self.assertEqual(db.execute('select * from plays').fetchall(),[(self.start,show.theme,1,1,1,1,1)])
            dump = ' '.join(db.iterdump())
            for private in ('テスト菓子','fixture-person','お気に入りの本','でも疲れていた'):
                self.assertNotIn(private,dump)
        plan(self.state,self.start+16*DAY,'hybrid')
        with self.db() as db:
            self.assertEqual(db.execute('SELECT response FROM topics WHERE title=?',(show.theme,)).fetchone()[0],10)

    def test_invalid_bank_survives_unchanged(self):
        path = self.state/DB_NAME
        path.write_bytes(b'invalid SQLite file')
        self.assertEqual(self.load(Mock(side_effect=TimeoutError()))['bank'],'local')
        with ExitStack() as stack, self.assertLogs(level='WARNING'):
            show = DeskShow.for_slot(stack,self.state,'hybrid',self.slot)
            self.assertIsNone(show.records)
            self.assertEqual(len(show.themes),4)
        self.assertEqual(path.read_bytes(), b'invalid SQLite file')

    def test_special_added_once_and_held_until_expiry_or_veto(self):
        data = rss(self.now, '初雪', '雪', '初雪の速報', '未登録のことば')
        report = self.load(Mock(return_value=data))
        self.assertEqual(report['specials'],1)
        selected = plan(self.state,self.start,'hybrid')
        self.assertIn('雪の日の布団脱出', {t[0] for t in selected.themes})
        self.assertTrue(any('雪が降ったから' in c[0] for c in selected.cases))
        with self.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM topics WHERE source='special'").fetchone()[0],2)
        # 即時障害で同じ枠の有効なデータは捨てない。再利用しても期限は延ばさない。
        self.now += 1200
        self.assertEqual(self.load(Mock(side_effect=error(404)))['specials'],1)
        plan(self.state,self.start,'hybrid',now=self.now-1200+TTL)
        with self.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM topics WHERE source='special'").fetchone()[0],0)

    def test_no_user_data_or_unsafe_content_from_database_on_reopen(self):
        plan(self.state,self.start,'hybrid')
        with Connection(self.state/DB_NAME) as db:
            db.execute("UPDATE topics SET content='untrusted'")
            db.execute("INSERT INTO signals VALUES(?,'google','外食','arbitrary',?)",
                       (self.start,self.start+100))
        result = plan(self.state,self.start,'hybrid')
        self.assertNotIn('untrusted',repr(result))
        self.assertNotIn('arbitrary',repr(result))

    def test_history_changes_selection_only_after_cooldown(self):
        plain = lineup(self.start,'hybrid')[1]
        target = next(t for t in catalog() if t.kind=='tier' and t.group=='趣味'
                      and t.title not in {e[0] for e in plain.themes})
        before = lineup(self.start,'hybrid',plays=[(target.title,self.start-13*DAY,1,15)])[1]
        after = lineup(self.start,'hybrid',plays=[(target.title,self.start-14*DAY,1,15)])[1]
        self.assertNotIn(target.data, before.themes)
        self.assertIn(target.data, after.themes)

    def test_new_judgments_share_ten_minutes_across_recovery_and_leave_last_appeal(self):
        now = [self.start + 3600]
        with ExitStack() as stack:
            show = DeskShow.for_slot(stack, self.state, 'news_tier', self.slot)
            show.clock = lambda: now[0]
            def post(body):
                return show.viewer(dict(source='twitch', viewer='user', comment=body))
            for i in range(20):
                turn = post('相談：深夜にカップ麺を食べた')
                show.begin(turn)
                list(turn.outputs(None, {}))
                now[0] += 30
                show.announce(turn, str(i))
                show.finish(turn, True)
            self.assertIsNone(post('相談：本を買った'))
            self.assertIsNotNone(post('控訴：疲れてた'))
            self.assertFalse(show.accepting_cases)
        with ExitStack() as stack:
            recovered = DeskShow.for_slot(stack, self.state, 'news_tier', self.slot)
            self.assertFalse(recovered.snapshot().accepting_cases)
            self.assertTrue(recovered.tier_started)
        self.assertEqual(plan(self.state, self.start + DAY, 'news_tier').judge_seconds, 0)

    def test_preparation_and_readiness_entrypoints_without_news(self):
        import contextlib
        import io
        import sys
        root = Path(__file__).resolve().parents[1]
        with patch.object(sys,'path',[str(root/'scripts'),*sys.path]):
            import prepare_japanese_news as prep
            import check_ja_slot_ready as check
        (self.state/'config.toml').write_text('[twitch_live]\nja_program="hybrid"\n[desk_sources]\ngoogle=true\n')
        argv = ['prepare_japanese_news.py','--state',str(self.state),'--env-file',str(self.state/'absent'),
                '--date','2026-12-15','--account-db',str(self.state/'absent-account')]
        stream = io.StringIO()
        def isolated(*args,**kwargs):
            return prepare(*args,**kwargs,clock=lambda:self.now,get=Mock(side_effect=error(429)))
        argv.extend(['--config',str(self.state/'config.toml')])
        with (patch.object(sys,'argv',argv),
              patch('ravora.desk_sources.prepare',side_effect=isolated),
              patch.object(prep.time, 'time', return_value=self.now),
              contextlib.redirect_stdout(stream)):
            prep.main()
        result = json.loads(stream.getvalue().removeprefix('JA_DESK_PREP '))
        self.assertEqual((result['bank'],result['status']),('ready','http_429'))
        self.assertFalse((self.state/'absent-account').exists())
        stream = io.StringIO()
        argv = ['check_ja_slot_ready.py','--state',str(self.state),'--config',str(self.state/'config.toml')]
        with (patch.object(sys,'argv',argv),
              patch.object(check,'datetime',wraps=datetime) as date, contextlib.redirect_stdout(stream)):
            date.now.return_value = datetime.fromtimestamp(self.now,JST)
            self.assertEqual(check.main(),0)
        result = json.loads(stream.getvalue().removeprefix('JA_SLOT_READY '))
        self.assertEqual((result['prepared'],result['active_signals']),(len(catalog()),0))

    def test_mixed_preparation_keeps_news_on_429_and_checks_both_banks(self):
        import contextlib
        import io
        import sys
        from ravora.settings import ProviderSettings
        with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
            import prepare_japanese_news as prep
            import check_ja_slot_ready as check
        (self.state/'config.toml').write_text(
            '[twitch_live]\nja_program="news_tier"\nconversation_series=true\n[desk_sources]\ngoogle=true\n'
            '[world_topics]\nenabled=true\narticle_reading=true\n')
        argv = ['prepare', '--state', str(self.state), '--date', '2026-12-15', '--env-file', 'absent',
                '--account-db', str(self.state/'conversation.sqlite3'), '--trends', str(self.state/'empty')]
        def limited(*args,**kwargs):
            return prepare(*args,**kwargs,clock=lambda:self.now,get=Mock(side_effect=error(429,'2400')))
        output = io.StringIO()
        argv.extend(['--config',str(self.state/'config.toml')])
        with (patch.object(sys, 'argv', argv),
              patch('ravora.desk_sources.prepare', side_effect=limited),
              patch('ravora.settings.load_settings', return_value=ProviderSettings(api_enabled=True, gemini_key='fixture')),
              patch.object(prep.time, 'time', return_value=self.now),
              patch.object(prep, 'prepare', return_value={'ready': 1}) as news,
              patch.object(prep, 'measure_voice', return_value={'measured':0}),
              patch('ravora.japanese_news_radio.prepare_radio', return_value=0), contextlib.redirect_stdout(output)):
            prep.main()
        self.assertIn('http_429',output.getvalue())
        self.assertIn('JA_NEWS_PREP_RESULT',output.getvalue())
        self.assertEqual(news.call_args.kwargs['deep_count'],3)
        (self.state/'ja-news-bank.sqlite3').touch()
        for minutes, expected in ((49,1),(50,0)):
            output = io.StringIO()
            argv = ['ready', '--state', str(self.state), '--config', str(self.state/'config.toml')]
            with (patch.object(sys,'argv',argv),
                  patch.object(check, 'spoken_minutes', return_value=(minutes, {}, 0)),
                  patch.object(check,'datetime',wraps=datetime) as date, contextlib.redirect_stdout(output)):
                date.now.return_value = datetime.fromtimestamp(self.now,JST)
                self.assertEqual(check.main(),expected)
            result = json.loads(output.getvalue().removeprefix('JA_SLOT_READY '))
            self.assertEqual((result['prepared'],result['active_signals']), (len(catalog()),0))
            self.assertEqual((result['news_target'],result['tier_minutes'],result['viewer_judge_minutes']), (50,60,10))

    def test_all_local_decisions_can_run_through_public_output(self):
        from ravora.desk_bank import Lineup
        from ravora.desk_catalog import specials
        from ravora.desk_decision import DeskTurn
        from ravora.ray_character import PublicOutput

        def hear(cue):
            turn = DeskTurn(cue)
            lines = list(turn.outputs(None, {}))
            for line in lines:
                PublicOutput.validate(dict(speech=line.speech, expression=line.expression, motion=line.motion))
            self.assertLessEqual(len(''.join(cue.fallback.lines)),180 if cue.judge else 90)
            show.announce(turn,'fixture')
            self.assertTrue(turn.announced)
        show = DeskShow('judge',0,7200,clock=lambda:0)
        for t in (*catalog(), *(r for group in specials().values() for r in group)):
            if t.kind=='judge':
                hear(show._case(*t.data))
                continue
            show = DeskShow('tier',0,7200,clock=lambda:0,selected=Lineup([t.data],[],()))
            for item in show.items:
                cue = show._tier(item)
                self.assertEqual(cue.fallback.value,show.items[item][0],(t.title,item))
                hear(cue)
            self.assertFalse(show.remaining)
            self.assertTrue(set('SF') <= set(show.placed.values()))

    def test_variety_between_days_and_persisted_cooldown_report(self):
        history = []
        for day in range(3):
            slot = self.start+day*DAY
            _, selected = lineup(slot,'hybrid',plays=history)
            families = {t.family for t in catalog() if t.kind=='tier' and t.data in selected.themes}
            if day:
                self.assertFalse(last & families)
            last = families
            history.extend((t[0],slot,1,0) for t in selected.themes)
        fetch = Mock(side_effect=error(404))
        self.assertTrue(self.load(fetch)['requested'])
        self.now += 1200
        report = self.load(fetch)
        self.assertEqual((report['status'],report['last_outcome'],report['requested']),('cooldown','http_404',False))

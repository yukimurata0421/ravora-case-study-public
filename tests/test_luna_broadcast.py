"""自動進行、口調、料金を実DBと通信をしない送信先で検証する。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from ravora import desk_tier, luna_budget as budget, luna_desk
from ravora.conversation import MemoryStore
from ravora.desk_catalog import board
from ravora.desk_decision import DeskTurn
from ravora.luna_request import request
from ravora.luna_tier import mentions, program_outputs
from ravora.luna_transport import PROFILE, TIER_PROFILE
from ravora.providers import ProviderError
from ravora.ray_register import register
from test_luna_tier_v2 import case, raw, proof


class Wording(unittest.TestCase):
    def test_past_vs_direction(self):
        cue = replace(case().cue,board=(('葉擦れ','B'),),remaining=('焚き火',))
        for ending in ('','。','！','。夜の音が戻る。'):
            self.assertFalse(desk_tier.unheard(cue,'雨音が前に出る'+ending))
        for text in ('前に出た焚き火と比べる。','前に出した焚き火。','前に言った焚き火。','前に話した波。',
                     '前に出る焚き火と比べる。','この前に出る。','前に出る。さっきの焚き火。','前に出る。焚き火より好き。'):
            self.assertTrue(desk_tier.unheard(cue,text),text)
        self.assertFalse(desk_tier.unheard(cue,'前に出た葉擦れと比べる。'))

    def test_size_and_sound_are_not_earlier_announcements(self):
        cue = replace(case().cue, board=(('小川','B'),), remaining=('焚き火',))
        for text in ('指先ほどの切符。','水音が前に出るけれど、波の音は静か。',
                     '水音が前に出るけれども、静か。','波が前に出るけど、嫌じゃない。'):
            self.assertFalse(desk_tier.unheard(cue,text),text)
        for text in ('先ほどの切符。','指先ほどの切符。先ほどの写真。',
                     '音は前に出るけれど、焚き火のほうが好き。','前に出たけれど、少し違う。',
                     '前に出るけれど焚き火の話。','前に出るけど、さっきの雨。'):
            self.assertTrue(desk_tier.unheard(cue,text),text)

    def test_stock_wording_also_prefers_soft_or_polite_endings(self):
        names = ['試作品'+str(i) for i in range(10)]
        _, _, items = board('主食 比較 おいしさ '+' '.join(names)).data
        self.assertEqual({k:rank for k,rank,_ in items},dict(zip(names,'SSAABBCCCF')))
        styles = [register(reason+'。') for _,_,reason in items]
        self.assertEqual(styles.count('feminine'),8)
        self.assertEqual(styles.count('polite'),2)

    def test_condition_is_a_boundary_but_compound_is_not(self):
        self.assertTrue(mentions('準備がまだなら散歩に傾く。','散歩'))
        self.assertTrue(mentions('語学ほど毎回の手順が決まっていない。','語学'))
        for text in ('雨なら散歩道はぬれる。','歩くなら朝散歩にしよう。','一人なら散歩靴を選ぶ。'):
            self.assertFalse(mentions(text,'散歩'))

    def test_quote_is_not_a_standalone_question_or_a_trailing_fragment(self):
        split = lambda text: list(desk_tier.narration_sentences(text))
        self.assertEqual(split('音がすれば「もう焼けた？」と見に行く。次は？'),
                         ['音がすれば「もう焼けた」と見に行く。','次は？'])
        self.assertEqual(split('『いいね！』と声を掛ける。'),['『いいね』と声を掛ける。'])
        for text in ('」と見に行く。','「途中。','「欠けた』と話す。'):
            with self.assertRaisesRegex(ValueError,'TIER_QUOTE'):
                split(text)
        self.assertTrue(desk_tier.wording('今回はこの段にしておくわ。'))
        self.assertFalse(desk_tier.wording('この段取りなら簡単ね。'))

    def test_register(self):
        for phrase in ('困るんだ。','好きなの。ここが決め手だ！','納得だろ？','答えはこれだ','そうだぞ。'):
            self.assertEqual(register(phrase),'blunt',phrase)
        for phrase in ('私はこれがいいの。','きれいね。どうかしら？','珍しいわね。','そうなのよ。'):
            self.assertEqual(register(phrase),'feminine',phrase)
        for phrase in ('おいしいです。','好きですよ。','待ちますね。'):
            self.assertEqual(register(phrase),'polite',phrase)
        for phrase in ('本を読んだ。','選んだ。','そうだよ。','隣だね。','甘いもの。'):
            self.assertEqual(register(phrase),'neutral',phrase)

    def test_no_free_topic_or_viewer_board(self):
        theme,criterion = next(iter(luna_desk.topics()))
        one,two,*_ = sorted(luna_desk.topics()[theme,criterion])
        c = replace(case().cue,theme=theme,rule=criterion,item=one,board=((two,'A'),),recent=())
        first = json.loads(luna_desk.draft_request(c))
        self.assertTrue(first['input'][0]['content'].startswith(desk_tier.DRAFT))
        self.assertEqual(first['text'],json.loads(luna_desk.draft_request(replace(c,board=())))['text'])
        for change in (dict(owner='abc'), dict(origin='abc'),dict(comment='本文'),dict(theme='個人の持込'),
                       dict(board=(('追加されたもの','B'),)),dict(recent=(('持参品','B','こんにちは。'),))):
            with self.assertRaises(ValueError):
                luna_desk.draft_request(replace(c,**change))

    def test_uses_same_validation_after_proof_and_cut(self):
        def run(first, second):
            turn = DeskTurn(case().cue)
            report = {}
            with patch.object(luna_desk,'automatic',return_value=True):
                answers = iter([first,second])
                lines = list(program_outputs(turn,lambda *_:next(answers),report,writer=luna_desk))
                return report,''.join(s.speech for s in lines)
        self.assertEqual(run(raw(),proof())[0]['source'],'model')
        for first,second in ((raw(),proof(verdict='subject',issue='品の取り違え')),
                             (raw(peer='ぶどう'),proof()), (raw(after='出番が多いの。'),proof()),
                             (raw(before='房が選べる。そこが大事だ。'),proof())):
            info,lines = run(first,second)
            self.assertEqual(info['source'],'invalid',info)
            self.assertNotIn('そこが大事だ。',lines)




class TestBudget(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'study.sqlite3'
        self.store = MemoryStore(self.path)
        self.store.start('first','trial','')
        self.store.start('second','trial','')
        self.amount = TIER_PROFILE.reserve(2048)
        self.limits = budget.Limits(100_000,hour=self.amount)

    def prepare(self,turn='first',stage='desk_tier',model=PROFILE.model):
        return self.store.prepare_call(turn,'openai','stream_generate',dict(purpose=stage,
                service_tier='fast',effort='none',route='ws'),model=model,mode='cloud')

    def dispatch(self,key):
        return budget.reserve(self.store,key,2048,1200,1,self.limits)

    def test_rolling_restart_and_unknown(self):
        a,b = self.prepare(), self.prepare('second')
        now = time.time()
        with patch('time.time',return_value=now):
            self.dispatch(a)
        self.store.call_state(a,'outcome_unknown')
        self.store = MemoryStore(self.path)
        with patch('time.time',return_value=now+3599),self.assertRaisesRegex(ProviderError,'HOUR_LIMIT'):
            self.dispatch(b)
        with patch('time.time',return_value=now+3601):
            self.assertEqual(self.dispatch(b),self.amount)
        with self.store.connect() as db:
            self.assertEqual(budget.usage(db,now+3601)['total'],2*self.amount)

    def test_day_crosses_midnight_and_the_total_does_not_reset(self):
        # JST 23時59分に予約した校正の料金は日付変更後にも残る。
        stamp = 1_798_124_340  # 2026-12-24 23:59 JST
        first = self.prepare(stage='desk_tier_review')
        second = self.prepare('second')
        self.limits = budget.Limits(2*self.amount,hour=self.amount,day=self.amount)
        with patch('time.time', return_value=stamp):
            self.dispatch(first)
        self.store.call_state(first,'outcome_unknown')
        self.store = MemoryStore(self.path)
        with patch('time.time', return_value=stamp+86399), self.assertRaisesRegex(ProviderError,'DAY_LIMIT'):
            self.dispatch(second)
        with patch('time.time', return_value=stamp+86400):
            self.assertEqual(self.dispatch(second),self.amount)
        with self.store.connect() as db:
            status = budget.status(db,self.limits,stamp+2*86400+1)
        self.assertEqual(status['day']['used_usd'],0)
        self.assertEqual(status['hour']['used_usd'],0)
        self.assertEqual(status['total']['remaining_usd'],0)
        with patch('time.time', return_value=stamp+2*86400+1), self.assertRaisesRegex(ProviderError,'TOTAL_LIMIT'):
            self.dispatch(self.prepare('first'))

    def test_duplicate_rejected_even_with_budget(self):
        self.limits = budget.Limits(100_000)
        first = self.prepare()
        self.dispatch(first)
        for k in (first,self.prepare(),self.prepare(model='other')):
            with self.assertRaises(ProviderError):
                self.dispatch(k)

    def test_concurrent_writers(self):
        def reserve_one(key):
            try:
                return self.dispatch(key)
            except ProviderError as error:
                return str(error)
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(reserve_one,[self.prepare(),self.prepare('second')]))
        self.assertCountEqual(responses,[self.amount,'LOCAL_LUNA_HOUR_LIMIT'])

    def test_malformed_existing_hold(self):
        k = self.prepare()
        self.store.call_state(k,'dispatched',attempted=True)
        with self.assertRaisesRegex(ProviderError,'INVALID_LUNA_LEDGER'):
            self.dispatch(self.prepare('second'))

    def test_stop_before_socket_and_no_refund_on_failure(self):
        sent = []
        class Socket:
            async def generate(self,wire,p,stats,admit):
                admit(len(wire)+24,p.output_limit,1)
                sent.append(1)
                raise TimeoutError()
                yield ''
        def send(turn,limit):
            asyncio.run(request(self.store,Socket(),limit,turn,'desk_tier',bytes(2000),check=None))
        with self.assertRaises(TimeoutError):
            send('first',self.limits)
        with self.assertRaisesRegex(ProviderError,'HOUR_LIMIT'):
            send('second',self.limits)
        self.assertEqual(sent,[1])
        with self.store.connect() as db:
            self.assertEqual(budget.usage(db,time.time())['total'],TIER_PROFILE.reserve(2024))
            self.assertCountEqual(db.execute('SELECT state,attempted FROM provider_calls').fetchall(),
                                  [('outcome_unknown',1),('cancelled_before_send',0)])

    def test_success_settlement_and_other_route(self):
        class Socket:
            async def generate(self,wire,p,stats,admit):
                admit(len(wire)+24,p.output_limit,1)
                stats.update(input_tokens=1200,cached_input_tokens=1024,cache_write_tokens=64,
                             cache_write_reported=True,output_tokens=123,total_tokens=1323,thought_tokens=0,
                             service_tier=p.tier,response_model=p.model,rpc_attempts=1)
                stats['cost_nanousd'] = p.price(stats)
                yield '{"speech":"いいわね。"}'
        info = {}
        result = asyncio.run(request(self.store,Socket(),self.limits,'first','viewer_reply',bytes(2000),
                                    check=None,info=info,settle=True))
        self.assertEqual(result['speech'],'いいわね。')
        with self.store.connect() as db:
            usage = budget.usage(db,time.time())
            self.assertEqual(usage['total'],(info['usage']['cost_nanousd']+999)//1000)
            self.assertEqual(usage['reserved'],PROFILE.reserve(2024))
        with self.assertRaisesRegex(ProviderError,'TOTAL_LIMIT'):
            budget.reserve(self.store,self.prepare('second'),2048,1200,1,budget.Limits(self.amount))

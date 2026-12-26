import importlib.util
import unittest
if not importlib.util.find_spec('av') or not importlib.util.find_spec('numpy') or not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
"""外部送信を行わずに、原文・話者・生成条件・採用後の照合を確認する。"""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from ravora import ray_speech as speech, ray_perspectives as rp
from ravora.article_reading import EditionHeld
from ravora.database import Database
from ravora.japanese_news_bank import article_json, article_from
from ravora.japanese_news_desk import deep_sources, numbered_sources
from ravora.japanese_news_evidence import source_groups
from ravora.luna_brief import feature_writer
from ravora.news_angles_ja import BBC, LENSES
from test_luna_feature import feature, line, SLOT, OPENING, VIEW, WHY

A = '図書館は事前に希望していた場所が使えなかったため、駅前の商店の協力で返却場所を決めた。'
B = '図書館は利用者から寄せられる希望を聞きつつ、来月の開館日を決める期限を今週末に設定した。'
C = '「駅に近いほうがいい」と話していた館長は、「この場所でしっかり考えていきたい」と語り、副館長は「人出が読めないので、土日の様子を見て、あとは担当者に任せたい」と話した。'


def proposal(*spans):
    art = feature()
    title, _, url, publisher = art.source_sections[0]
    return replace(art, source_sections=((title, OPENING+''.join(spans), url, publisher),))


def output(payload, label='direct', weight=.98):
    answers = {}
    for key,q in payload['questions'].items():
        options = q['criteria']
        pick = label(key) if callable(label) else label
        probabilities = {k:weight if k==pick else (1-weight)/(len(options)-1) for k in options}
        answers[key] = dict(type='choice',choice=pick,probabilities=probabilities,confidence=weight)
    return dict(model=rp.LTS, answers=answers)


def yes(stage, payload):
    return output(payload,'clear' if stage=='perspective_check' else 'direct')


class RelationTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Database(Path(tmp.name)/'trial.db')
        self.art = proposal(A, B)

    def plan(self, draft='first', judge=yes, article=None):
        return speech.plan_article(self.store,SLOT,article or self.art,draft=draft,perspective_judge=judge)

    def test_ja(self):
        self.assertEqual(35,len(set(x[0] for x in BBC)))
        self.assertEqual(len({lens.question for lens in LENSES.values()}),21)
        for key,lens in LENSES.items():
            if key.startswith('b'):
                self.assertEqual(lens.name, BBC[int(key[1:])-1][1])
            self.assertNotIn(lens.name, ('嘲笑','先行きの予想','有名人の素顔'))
            self.assertTrue(lens.requires and lens.question.endswith('？'))
            self.assertRegex(lens.name, '[ぁ-んァ-ン一-龠]')

    def test_numbered_reprints_and_limit(self):
        art = replace(self.art,source_sections=self.art.source_sections+(
            ('別媒体',OPENING+A+B,'https://example.org/copy','出典'),))
        _, refs = numbered_sources(deep_sources(art))
        _, groups = source_groups(art,refs)
        self.assertEqual(list(groups),['0-0','0-1','0-2'])
        pool = rp.candidates(art)
        self.assertTrue(1<len(pool)<=rp.MAX_LINKS)
        self.assertEqual({x.focus.key for x in pool},{'0-1','0-2'})
        self.assertNotIn('https', rp.request(pool)['state'])

    def test_unclear_address_or_malformed_replies_never_authorize(self):
        for label, weight in [('unclear',.99),('related',.94),('conflict',.95),('direct',.54)]:
            with self.subTest(label=label), self.assertRaises(EditionHeld):
                self.plan(judge=lambda stage,p:output(p,label,weight))
        items = rp.candidates(self.art)
        ask = rp.request(items)
        for mutate in (lambda r:r.update(model='unknown'),lambda r:r['answers'].pop('p0'),
                       lambda r:r['answers']['p0'].update(confidence=float('nan')),
                       lambda r:r['answers']['p0']['probabilities'].update(direct=0.01),
                       lambda r:r['answers']['p0'].update(type='noul')):
            result = output(ask)
            mutate(result)
            with self.assertRaises(ValueError):
                rp.assess(items,ask,result)
        with self.store.connect()as db:
            self.assertEqual(db.execute('SELECT count(*) FROM ray_news_plans').fetchone(), (0,))

    def test_public_only_and_reopen(self):
        send = Mock(side_effect=yes)
        with self.assertRaises(ValueError):
            self.plan(judge=send,article=replace(self.art,retrieval=()))
        send.assert_not_called()
        first = self.plan(judge=send)
        self.assertEqual(self.plan(judge=send),first)
        self.assertEqual(send.call_count,1)
        self.assertEqual(article_from(article_json(first)),first)
        self.assertFalse(any(x in first.speech_plan for x in ('図書館','://','原文','希望')))
        before = speech.plan_article(self.store,SLOT,self.art,draft='previous')
        self.assertNotIn('focus', json.loads(before.speech_plan))
        with self.assertRaisesRegex(ValueError,'MISSING_FOCUS'):
            self.plan('previous',judge=send)
        self.assertEqual(send.call_count,1)

    def test_adoption_only_and_topic_scope(self):
        first = self.plan()
        choice = speech.Choice.decode(first.speech_plan)
        f = choice.focus[0]
        self.assertTrue(self.plan('held').speech_plan)
        self.assertEqual(speech.Choice.decode(self.plan('another').speech_plan).related,0)
        span = {'0-1':A,'0-2':B}[f.key]
        lines = [line(t, 'view/ray-0', span) for t in (VIEW,WHY)]
        for _ in range(2):
            speech.prepared(self.store,SLOT,first,lines,draft='first')
        nxt = speech.Choice.decode(self.plan('next').speech_plan)
        self.assertNotEqual(nxt.focus[0].anchor, f.anchor)
        self.assertEqual((nxt.related,nxt.recent),(1,1))
        other = speech.Choice.decode(self.plan('other',article=replace(self.art,edition=replace(self.art.edition,subject='商店街のアーケード'))).speech_plan)
        self.assertEqual((other.related,other.recent),(0,1))
        with self.store.connect()as db:
            data, = db.execute('SELECT features FROM ray_news_plans WHERE prepared IS NOT NULL').fetchone()
            self.assertEqual(json.loads(data)['lens'],f.axis)
            self.assertIn(f.family,data)
            self.assertNotIn('図書館',data)
            self.assertEqual(db.execute('SELECT count(*) FROM ray_speech_history').fetchone(), (0,))

    def test_fixed_clause_only_and_rejection(self):
        art = proposal(C)
        items = rp.candidates(art)
        self.assertGreaterEqual(len({x.text for x in items}),2)
        for item in items:
            self.assertIn(item.text,C)
            self.assertFalse('近い' in item.text and '担当者' in item.text)
        planned = self.plan(article=art)
        f = speech.Choice.decode(planned.speech_plan).focus[0]
        with self.assertRaises(ValueError):
            f.resolve(art,'0',C+'別の文。')
        with self.assertRaises(ValueError):
            replace(f,axis='別の命令です')
        lines = [line(VIEW,'view/ray-0', C)]
        self.assertTrue(rp.review(planned,lines,yes))
        self.assertFalse(rp.review(planned,lines,lambda _,p:output(p,lambda k:'error'if k=='person' else 'clear')))
        with self.assertRaises(ValueError):
            rp.review(planned,[line(VIEW,'view/ray-0',B)],yes)

    def test_opinion_binds_the_supported_question_and_chosen_source(self):
        planned = self.plan(article=proposal(C))
        choice = speech.Choice.decode(planned.speech_plan)
        focus, = choice.focus
        ask = Mock(return_value={'idea': None})
        entry = feature_writer(ask, choice=choice, article=planned)
        data = dict(broadcast_jst='2026-12-24T19:00+09:00', earlier=[], chapter='ray',
                    sources=[dict(id='0', excerpts={'0-2': B})])
        self.assertIsNone(entry('ja_deep_write','',data,{},1600,.3))
        ask.assert_not_called()
        data['sources'][0]['excerpts'][focus.key] = C
        entry('ja_deep_write','',data,{},1600,.3)
        request = ask.call_args.args
        self.assertIn(LENSES[focus.axis].question,request[1])
        self.assertNotIn(speech.ANGLES[choice.angle][2],request[1])
        self.assertEqual(request[2]['sources'],[dict(id='0',excerpts={focus.key:focus.resolve(planned,0,C)})])
        self.assertNotIn('family',json.dumps(request[2]))
        self.assertEqual(request[3]['properties']['idea']['type'], 'object')
        ask.return_value = dict(idea=dict(left='', right='', take=VIEW, why=WHY, switch='違っていたら。'))
        self.assertIsNone(entry('ja_deep_write', '', data, {}, 1600, .3))

    def test_requires_two_cues_and_a_reason_even_without_a_counterfactual(self):
        art = self.plan(article=proposal(A))
        choice = speech.Choice.decode(art.speech_plan)
        f, = choice.focus
        body = dict(broadcast_jst='2026-12-24T19:00+09:00', earlier=[], chapter='ray',
                    sources=[dict(id='0', excerpts={f.key:A})])
        reason = '駅前のお店と協力すれば、場所が使えなくても別の方法が残るからです。'
        take = '私には、商店に協力を求める工夫が印象的です。'
        for why, switch, wanted in ((reason, '', True), ('', reason, False), ('', '', False)):
            raw = dict(left='希望していた場所', right='商店の協力', take=take, why=why, switch=switch)
            entry = feature_writer(Mock(return_value=dict(idea=raw)), choice=choice, article=art)
            self.assertEqual(bool(entry('ja_deep_write', '', body, {}, 1600, .3)), wanted)

    def test_conflicting_or_removed_source_is_never_reinstated(self):
        from ravora.luna_brief import _plan
        art = self.plan(article=proposal(A))
        choice = speech.Choice.decode(art.speech_plan)
        f, = choice.focus
        docs, _ = numbered_sources(deep_sources(art))
        entries = dict(what=['0-0'],ray=[f.key],background=[],views=[],impact=[],extra=[],omit=[],conflicts=[])
        schema = {'properties':dict.fromkeys(entries,{})}
        for reason in ('omit','conflicts'):
            with self.subTest(reason=reason):
                ask = Mock(return_value=dict(entries, **{reason:[f.key]}))
                self.assertIsNone(_plan(ask,'',dict(sources=docs),schema,700,0,choice=choice,article=art))
        ask = Mock(return_value=entries)
        self.assertEqual(_plan(ask,'',dict(sources=docs),schema,700,0,choice=choice,article=art)['ray'], [f.key])

    def test_legacy_voice_metadata_and_question_isolation(self):
        old = self.plan()
        choice = speech.Choice.decode(old.speech_plan)
        data = json.loads(old.speech_plan)
        for key,bad in [('axis','質問を変える'),('key','0-1;'),('anchor','x'*64),('fragment','text')]:
            with self.subTest(key=key),self.assertRaises(ValueError):
                tampered = dict(data,focus=[dict(data['focus'][0], **{key:bad})])
                speech.Choice.decode(json.dumps(tampered))
        with self.assertRaises(ValueError):
            choice.news(A)
        with self.assertRaises(ValueError):
            speech.Choice.decode(json.dumps(dict(data,focus=[data['focus'][0]]*2)))


    def test_only_planned_source_can_reach_luna(self):
        art = self.plan()
        choice = speech.Choice.decode(art.speech_plan)
        primary, alternate = choice.focus
        docs,_ = numbered_sources(deep_sources(art))
        plan = dict(what=['0-0'], background=[primary.key], ray=[alternate.key],
                    views=[], impact=[], extra=[], omit=[], conflicts=[])
        send = Mock(side_effect=[plan,{'idea':None}])
        writer = feature_writer(send,choice=choice,article=art)
        stamp = '2026-12-24T19:00+09:00'
        selected = writer('ja_deep_plan','',dict(broadcast_jst=stamp,sources=docs),
                          {'properties':dict.fromkeys(plan,{})},1000,0)
        self.assertEqual(selected['ray'],[alternate.key])
        form = send.call_args.args[3]['properties']
        self.assertEqual(form['ray']['items']['enum'],[primary.key,alternate.key])
        writer('ja_deep_write','',dict(broadcast_jst=stamp,chapter='ray',sources=docs),
               {},1000,.5)
        self.assertIn(LENSES[alternate.axis].question,send.call_args.args[1])
        self.assertEqual(list(send.call_args.args[2]['sources'][0]['excerpts']),[alternate.key])

    def test_no_usable_option_abstains_and_does_not_send_more(self):
        art = self.plan()
        choice = speech.Choice.decode(art.speech_plan)
        docs,_ = numbered_sources(deep_sources(art))
        plan = dict(what=['0-0'],background=[],ray=[],views=[],impact=[],extra=[],omit=[],conflicts=[])
        send = Mock(return_value=plan)
        writer = feature_writer(send, choice=choice, article=art)
        data = dict(broadcast_jst='2026-12-24T19:00+09:00',sources=docs)
        self.assertIsNone(writer('ja_deep_plan','',data,{'properties':dict.fromkeys(plan,{})},1000,0))
        send.assert_called_once()


class JudgeBudget(TestCase):
    def setUp(self):
        import io
        from ravora.jev_news import JevNews
        self.request = rp.request(rp.candidates(proposal(A)))
        self.ledger = Mock()
        self.ledger.reserve.return_value = 123
        self.http = Mock()
        self.judge = JevNews(self.ledger,'dummy',transport=self.http)
        self.reply = dict(output(self.request),usage=dict(input_tokens=123,output_tokens=10))
        self.reply_stream = io.BytesIO(json.dumps(self.reply).encode())
        self.reply_stream.headers = {}
        self.http.open.return_value = self.reply_stream

    def test_no_send_if_reservation_fails(self):
        self.ledger.reserve.side_effect = ValueError('LIMIT')
        with self.assertRaisesRegex(ValueError,'LIMIT'):
            self.judge('perspective_match',self.request)
        self.http.open.assert_not_called()
        self.ledger.unknown.assert_not_called()
        self.ledger.finish.assert_not_called()

    def test_does_not_retry_unknown(self):
        self.http.open.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.judge('perspective_match',self.request)
        self.http.open.assert_called_once()
        self.ledger.unknown.assert_called_once()
        self.ledger.finish.assert_not_called()

    def test_strict_response_preserves_hold(self):
        from ravora.providers import ProviderError
        import io
        for changes in [dict(model='wrong'),dict(usage={}),dict(usage=dict(input_tokens=65537))]:
            stream = io.BytesIO(json.dumps(dict(self.reply,**changes)).encode())
            stream.headers = {}
            self.http.open.return_value = stream
            with self.subTest(changes=changes), self.assertRaises(ProviderError):
                self.judge('perspective_match',self.request)
        self.assertEqual(self.ledger.unknown.call_count,3)
        self.ledger.finish.assert_not_called()

    def test_bound_wire_and_usage(self):
        from hashlib import sha256
        result = self.judge('perspective_match',self.request)
        self.assertEqual(result,self.reply)
        endpoint,_,wire = self.http.open.call_args.args
        self.assertEqual(endpoint,'https://api.typesafe.ai/v1/systemone')
        self.ledger.reserve.assert_called_once_with('perspective_match',rp.LTS,sha256(wire).hexdigest(),2753)
        key,stats,_,answer,_ = self.ledger.finish.call_args.args
        self.assertEqual((key,stats['input_tokens'],stats['rpc_attempts'],stats['provider_id']),(123,123,1,False))
        self.assertEqual(answer,self.reply)
        self.ledger.unknown.assert_not_called()


class Preparation(TestCase):
    """準備、採用または保留、読取専用で再オープンまで、外部通信なしで行う。"""
    import test_luna_news_launch as launch
    setUp = launch.Launch.setUp
    tearDown = launch.Launch.tearDown
    newsroom = launch.Launch.newsroom
    inspect = launch.Launch.inspect

    def prepare(self, judge):
        from test_japanese_news_bank import article, prep, PICKUP, RELATED
        from test_luna_feature import BASIS, DETAIL
        from test_luna_migration import Local
        from ravora.luna_news import LunaBank

        last = 'お昼に近くを通れるなら、窓口も助かるわね。'
        local = Local()
        local.answer = Mock(side_effect=[
            dict(what=['0-0', '0-1'], background=['0-2', '0-3'], impact=[], views=[],
                 ray=['0-4'], extra=[], conflicts=[], omit=[]),
            dict(facts=[dict(anchor='0-0', speech='図書館が駅前に本を返せるポストを追加します。'),
                        dict(anchor='0-1', speech='閉館時刻は今まで通り午後7時です。')]),
            dict(verdict=dict(id0='新事実', id1='新事実'), coherent=True),
            dict(facts=[dict(anchor='0-2', speech='分館から駅までは距離があります。'),
                        dict(anchor='0-3', speech='市では利用者に要望を尋ねています。')]),
            dict(verdict=dict(id0='新事実', id1='新事実'), coherent=True),
            dict(idea=dict(left='返却ポスト', right='閉館後', take=VIEW, why=WHY, switch=last)),
            dict(verdict=dict(id0='判断', id1='理由', id2='仮定'), coherent=True, reason_index=1),
            dict(audit=dict(id0='新しい報道', id1='新しい報道', id2='新しい報道', id3='新しい報道',
                            id4='本人の判断', id5='判断の理由', id6='明示した仮定'), lead_ok=True, omit=[]),
        ])
        settings, store, model, default = self.newsroom(local)
        self.assertIsNone(default.perspective_judge)
        bank = LunaBank(store, self.window, perspective_judge=judge)
        sample = article('library')
        background = '市内の分館は駅から離れた場所にあります。市は利用する人に希望を聞きました。'
        basis = BASIS.replace('閉館後も利用でき', '閉館後も使えるよう工夫され')
        section = ('駅前の返却ポスト', OPENING+DETAIL+background+basis, sample.edition.url, '放送局')
        other = ('図書館の利用', DETAIL, RELATED, '新聞社')
        story = replace(sample, edition=replace(sample.edition, title=section[0]), source_sections=(section, other))
        bank.record(SLOT, PICKUP, SLOT-1800, 'ready', story, category='economy')
        result = prep.deepen(bank, SLOT, prep.news_writer(store, settings, model, SLOT), clock=lambda:SLOT-900)
        self.assertEqual(len(local.bodies), 8)
        self.assertEqual([x.args[0] for x in judge.call_args_list], ['perspective_match', 'perspective_check'])
        with store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM ray_speech_history').fetchone(), (0,))
            self.assertEqual(db.execute('SELECT count(*) FROM ray_news_plans WHERE prepared IS NOT NULL').fetchone(),
                             (result['written'],))
        model.close()
        self.clock.return_value = SLOT
        return result, self.inspect(), last

    def test_reopen_with_same_evidence_and_without_new_calls(self):
        from feature_check import feature_lines, missing
        judge = Mock(side_effect=yes)
        result, bank, last = self.prepare(judge)
        self.assertEqual(result['written'], 1)
        self.assertTrue(bank.readonly)
        story = bank.deep(SLOT, SLOT)[0][1]
        self.assertTrue(speech.Choice.decode(story.speech_plan).focus)
        lines = feature_lines(story, missing, bank=bank)
        self.assertEqual([l.text for l in lines[-3:]], [VIEW, WHY, last])
        self.assertEqual(len(lines), 7)
        self.assertEqual(judge.call_count, 2)

    def test_misattribution_blocks_promotion_and_history(self):
        def conflict(stage, body):
            if stage == 'perspective_check':
                return output(body, lambda key: 'error' if key == 'person' else 'clear')
            return yes(stage, body)
        result, bank, _ = self.prepare(Mock(side_effect=conflict))
        self.assertEqual((result['written'], result['declined']), (0, 1))
        self.assertFalse(bank.deep(SLOT, SLOT))

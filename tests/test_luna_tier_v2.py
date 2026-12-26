"""開発用の自動進行。外部と接続せず、校正結果と番組の発話を別に確認する。"""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock

from ravora.desk_decision import DeskTurn
from ravora.luna_tier import LunaTierProgram, draft_request, mentions, program_outputs
from ravora.luna_transport import TIER_PROFILE
from ravora.providers import compact_inquiry_body
from ravora.conversation import reply_reservation

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from test_luna_tier import example


def case():
    c = example()
    cue = replace(c.cue, board=(('りんご','B'), ('いちご','A')), remaining=('ぶどう',),
                  recent=(('いちご','A','今の一口はどう？'),))
    bound = reply_reservation(len(compact_inquiry_body(*cue.request(), 1200, .65)), 1200)
    return replace(c, cue=cue, calls=({'reserved':bound},))


def raw(**kw):
    return dict(dict(rank='A', before='房を一つ持ち上げる。これなら片手で食べやすいね。',
                     peer='りんご', after='りんごと違って、房のままつまめるのがいい。皮をむく時だけは少し待ってね。',
                     question=''), **kw)


def proof(**kw):
    return dict(dict(verdict='ok', issue='', before='', after='', extra='', question=''), **kw)


def request(wire):
    return json.loads(json.loads(wire)['input'][1]['content'][0]['text'])


class Program(unittest.TestCase):
    def replay(self, first=None, second=None, cue=None):
        turn = DeskTurn(cue or case().cue)
        report = {}
        self.sent = []

        def send(stage, wire):
            self.sent.append((stage,request(wire)))
            return (first or raw()) if len(self.sent)==1 else (second or proof())

        stream = program_outputs(turn, send, report)
        self.assertEqual(next(stream).speech,turn.cue.lead)
        self.assertFalse(self.sent)
        rest = [item.speech for item in stream]
        self.assertIn(turn.cue.announcement(turn.decision.value),rest)
        return report, ''.join(rest)

    def test_frozen_board_and_no_hidden_context(self):
        c = case().cue
        wire = draft_request(c)
        obj = json.loads(wire)
        data = request(wire)
        self.assertIs(obj['store'],False)
        self.assertNotIn('previous_response_id',obj)
        self.assertEqual(obj['max_output_tokens'],1200)
        self.assertEqual(obj['text']['format']['schema']['properties']['peer']['enum'],['りんご','いちご'])
        self.assertNotIn('ぶどう',wire.decode())
        self.assertEqual(data['recent'][0]['remark'],'今の一口はどう？')
        self.assertEqual(data['placed'],dict(c.board))
        self.assertNotEqual(data['opening'],request(draft_request(example().cue))['opening'])
        for changed in (dict(owner='本人'),dict(comment='投稿'),dict(origin='持ち込み'),
                        dict(kind='add'),dict(board=())):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                draft_request(replace(c, **changed))

    def test_first_item_compares_two_uses_without_a_peer(self):
        result,_ = self.replay(raw(peer='',after='皮を残せば手を汚しにくいね。皮がない時は汁がはねそう。'),
                               cue=example().cue)
        self.assertEqual(result['source'],'model')
        self.assertEqual(self.sent[1][1]['peer'],'')

    def test_same_draft_and_silent_correction(self):
        report,output = self.replay(second=proof(after='りんごは切る手間がいるけど、房は小さい。片手を空けたまま楽しめるね。',
                                                 issue='同じ例を二度使う'))
        self.assertEqual(report['source'],'model')
        self.assertEqual(report['review_edits'],['after'])
        self.assertEqual(report['review_note'],'同じ例を二度使う')
        self.assertNotIn(report['review_note'],output)
        self.assertIn('切る手間',output)
        self.assertEqual([v[0] for v in self.sent],['desk_tier','desk_tier_review'])
        self.assertEqual(self.sent[1][1]['draft'],{k:v for k,v in raw().items() if k!='peer'})

    def test_rejection_keeps_reason_and_uses_stock(self):
        info,out = self.replay(second=proof(verdict='rank',issue='判定が逆',after='こちらは読まない。'))
        self.assertEqual(info['review_code'],'rank')
        self.assertEqual(info['review_note'],'判定が逆')
        self.assertEqual(info['source'],'invalid')
        self.assertIn('手軽さが大事',out)
        self.assertNotIn('読まない',out)
        self.assertNotIn('判定が逆',out)

    def test_missing_or_unplaced_peer_is_not_spoken(self):
        info,out = self.replay(raw(peer='ぶどう'))
        self.assertEqual(len(self.sent),1)
        self.assertEqual(info['source'],'invalid')
        self.assertNotIn('ぶどう',out)
        info,out = self.replay(raw(after='大きな房をつまみたい。皮の薄さも大事だね。'))
        self.assertEqual(info['reason'],'LUNA_PEER_MISSING')
        self.assertNotIn('大きな房',out)
        self.assertEqual(info['decision'],'B')
        self.assertTrue(mentions('「靴」は片方ずつ履く。','靴'))
        self.assertFalse(mentions('靴下とは違う。','靴'))
        self.assertFalse(mentions('スケート靴の話。','靴'))

    def test_name_must_survive_time_trimming(self):
        tail = 'りんごとはずいぶん違う。'
        long = ('一口ぶんだけ先に外して、小さなお皿の端に並べる。'
                '空いた片手で紙のページをゆっくりめくって、次の展開を目で追う。'
                '手元を見ずにつまめる大きさだからこその安心感があるね。'
                '飲み物がそばにあっても、こちらへ先に手を伸ばす瞬間がありそう。'
                'そこまで準備できたら、もう一房ほしくなっちゃうかもしれない。'
                '逆に、立ったまま皮をむいて分けるのは、ちょっと難しいかな。'
                '両手がふさがる荷物の多い日は、帰り着くまでおやつの時間を待とう。')
        info,out = self.replay(raw(after=long+tail))
        self.assertGreater(info['cut_sentences'],0)
        self.assertEqual(info['reason'],'LUNA_PEER_MISSING')
        self.assertNotIn('小さなお皿',out)

    def test_original_safety_and_invalid_review(self):
        info,_ = self.replay(raw(before='電話番号を公表しよう。'))
        self.assertEqual((info['reason'],len(self.sent)),('TIER_TEXT',1))
        info,_ = self.replay(second=proof(verdict='unknown'))
        self.assertEqual(info['reason'],'LUNA_REVIEW_SCHEMA')
        info,out = self.replay(second=proof(after='りんごの電話番号が必要です。ほかの手はない。'))
        self.assertEqual(info['source'],'invalid')
        self.assertNotIn('電話番号',out)


class Preparation(unittest.IsolatedAsyncioTestCase):
    async def test_prepare_does_not_send_a_generation(self):
        socket = AsyncMock()
        p = LunaTierProgram(socket)
        send = Mock()
        turn = DeskTurn(case().cue)
        with self.assertRaisesRegex(RuntimeError,'LUNA_NOT_PREPARED'):
            p.outputs(turn,send,{})
        self.assertGreaterEqual(await p.prepare(),0)
        socket.connect.assert_awaited_once()
        socket.generate.assert_not_called()
        self.assertEqual(next(p.outputs(turn,send,{})).speech,turn.cue.lead)
        send.assert_not_called()
        await p.close()
        self.assertFalse(p.ready)
        socket.connect.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await p.prepare()
        self.assertFalse(p.ready)

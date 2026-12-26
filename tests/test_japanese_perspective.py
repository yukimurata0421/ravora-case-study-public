from dataclasses import asdict
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from ravora.article_reading import Article, Edition
from ravora.conversation import MemoryStore
from ravora.conversation_series import estimated_seconds
from ravora.japanese_editorial_angles import editorial_angle
from ravora.japanese_perspective import basis_for, commentary_plan, read_take
from ravora.japanese_program import SCHEMA, evidence_key, fit_chapters, normal, readings
from ravora.providers import GeminiText, compact_inquiry_body


class JapanesePerspectiveTests(unittest.TestCase):
    slot = 1796724000
    url = 'https://example.jp/library'
    def program(self):
        ed=Edition('ja','図書館','','図書館','2026/12/06','発表元',self.url,'',self.url,())
        text='返却口を子どもの高さに変更できる仕組みを採用しています。'
        a=Article(ed,('図書館',),'図書館',(),self.slot+7200,origin='publisher_event',discovery='x_jp',
                  x_poll=1,x_ranks=(1,),event_terms=('図書館',),discovery_region='JP',x_observed=self.slot-30,
                  source_sections=(('設計',text,self.url,'発表元'),))
        c=dict(text=text,heading='設計',proof='a'*64,urls=[self.url],written_for=self.slot,
               source_hash=evidence_key(a,[self.url]))
        t=dict(key=a.topic_key,title='図書館',article=asdict(a),available=[c],target_minutes=20)
        fit_chapters([t],[])
        return dict(schema=SCHEMA,slot=self.slot,goal_seconds=7200,topics=[t])

    def test_aired_copy_contains_the_reason_and_sums_exactly_once(self):
        p=self.program()
        raw='返却口の高さに注目したよ。|子ども自身の手が届くかどうかで、一人で返せる場所の意味が変わるから。'
        def write(rows,contexts):
            self.assertIn('返却口',rows[0]);return [raw]
        commentary_plan(p,{},[],write)
        t=p['topics'][0]
        read=readings(json.loads(json.dumps(p)),p['slot'])[t['key']]
        self.assertEqual(len(read[1]),2)
        self.assertIn('子ども自身', ''.join(l.text for l in read[1][1]))
        self.assertEqual(t['perspective_seconds'],estimated_seconds([raw.replace('|','')],'ja'))
        self.assertAlmostEqual(p['seconds'],t['explanation_seconds']+t['perspective_seconds'])
        tomorrow=self.program()
        tomorrow['slot']+=86400
        prev=[normal(c['text']) for c in t['chapters']]
        fit_chapters(tomorrow['topics'],prev)
        commentary_plan(tomorrow,{self.slot:p},prev,Mock(side_effect=AssertionError('reused take should incur no call')))
        self.assertAlmostEqual(tomorrow['overlap_seconds'],tomorrow['seconds'])
        t['chapters'][1]['reason']='資料にない結論に差し替えた。'
        with self.assertRaises(ValueError):
            readings(p,p['slot'])

    def test_missing_or_generic_take_does_not_fill_a_subject(self):
        p=self.program()
        t=p['topics'][0]; _,basis=basis_for(t)
        self.assertIsNone(read_take('返却口が気になる|もっと知りたいです',basis,t['chapters'][0],set()))
        self.assertIsNone(read_take('返却口を見ました|2020年に訪れたことがあります。',basis,t['chapters'][0],set()))
        commentary_plan(p,{},[],lambda rows,contexts:[])
        self.assertEqual((p['seconds'],t['chapters']),(0,[]))
        self.assertGreater(t['held_explanation_seconds'],0)

    def test_literal_point_needs_its_own_reason_and_roundtrips(self):
        topic=self.program()['topics'][0]
        _,basis=basis_for(topic)
        chapter=topic['chapters'][0]
        self.assertIsNone(read_take('返却口|返却口を採用した点が面白いから。',basis,chapter,set()))
        actual=read_take('返却口|子どもが自分の手で本を返せる高さかを考えたくなる。',basis,chapter,set())
        self.assertIn('返却口',actual['point'])
        self.assertEqual(actual,read_take(actual['point']+'|'+actual['reason'],basis,chapter,set()))

    def test_given_a_legal_suffix_confirm_the_spelling_in_the_cited_source(self):
        plan=self.program()
        t=plan['topics'][0]
        c=t['chapters'][0]
        c['text']='全国図書協会が発表した。'.replace('協会','会社')+c['text']
        sec=list(t['article']['source_sections'][0])
        sec[1]='全国図書協会が発表した。'+sec[1]
        t['article']['source_sections']=[sec]
        commentary_plan(plan,{},[],lambda rows,contexts:['返却口|子ども自身で本を返せるかは手の届く高さで変わるよね。'])
        self.assertIn('全国図書協会',t['chapters'][0]['text'])

    def test_source_roles_apply_to_an_unseen_subject_and_keep_the_authored_take_first(self):
        p=self.program()
        t=p['topics'][0]
        t['chapters'][0]['text']='書籍検索をNorthが開発し、Leafが提供しています。'
        basis,raw=editorial_angle(t['chapters'][0])
        self.assertIn(basis,t['chapters'][0]['text'])
        self.assertIn('Leaf',raw)
        self.assertIn('使う側',raw)
        self.assertIsNone(editorial_angle({'text':'本日、書籍検索の予定が公開されました。'}))
        take='書籍検索を作るNorthと届けるLeafで担当が違うんだね。|画面を見るだけではわからない二人分の仕事を想像できるから。'
        commentary_plan(p,{},[],lambda rows,contexts: [take])
        chapter=next(c for c in t['chapters'] if c['kind']=='perspective')
        self.assertEqual(chapter['method'],'cloud_writer')
        self.assertIn('画面を見るだけ',chapter['text'])

    def test_shared_element_distinguishes_two_forms_from_a_pair_of_different_materials(self):
        one=editorial_angle({'text':'木の薄板と木の太い柱を組み合わせる。'})
        self.assertIn('同じ木を二つの形で',one[1])
        two=editorial_angle({'text':'金属板とシリコンを組み合わせる。'})
        self.assertNotIn('同じ木を',two[1])

    def test_reservation_uses_actual_compact_utf8_body(self):
        model=object.__new__(GeminiText)
        model.s=Mock(gemini_model='gemini-3.5-flash-lite',gemini_key='fixture')
        data=['静かな図書館'];schema={'type':'array','items':{'type':'string'}}
        body=compact_inquiry_body('日本語',data,schema,80,.55)
        def opened(url,headers,payload):
            self.assertEqual(payload,body)
            return BytesIO(json.dumps({'candidates':[{'finishReason':'STOP','content':{'parts':[{'text':'[]'}]}}]}).encode())
        model.http=Mock(open=opened)
        dispatch=Mock()
        model.inquiry_request('日本語',data,schema,80,.55,dispatch,compact=True)
        dispatch.assert_called_once_with(len(body),80)



if __name__=='__main__':
    unittest.main()

"""外部通信せず、試験用の課金境界・権限・ストリーム終端を確認。"""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from ravora.host_reply import schema
from ravora.openai_voice import (PROFILES, Responses, ResponseError, decode, load_key, payload)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))


async def events(profile, *, tier=None, finish=True, checked='{}'):
    for delta in ('{','}'):
        yield {'type':'response.output_text.delta','delta':delta}
    yield {'type':'response.output_text.done','text':checked}
    if finish:
        yield dict(type='response.completed',response=dict(
            model=profile.model,service_tier=tier or profile.tier,status='completed',
            usage=dict(input_tokens=2000,output_tokens=80,total_tokens=2080,
                       output_tokens_details={'reasoning_tokens':10},
                       input_tokens_details=dict(cached_tokens=1000,cache_write_tokens=500))))


class ResponsesTests(unittest.IsolatedAsyncioTestCase):
    def test_schema(self):
        source = schema(kanon=True,focus_text='え'*110)
        for name,p in PROFILES.items():
            request=json.loads(payload(p,'test',['え'],source))
            self.assertFalse(request['store'])
            self.assertEqual(request['reasoning']['effort'],'low' if name=='sol' else 'none')
            self.assertEqual(request['service_tier'],'fast' if name=='luna' else 'default')
            actual=request['text']['format']['schema']
            self.assertEqual(list(actual['properties']),source['propertyOrdering'])
            self.assertNotIn('propertyOrdering',json.dumps(actual))
            self.assertFalse(actual['properties']['public_output']['additionalProperties'])

    async def test_stream(self):
        for p in PROFILES.values():
            usage={}
            self.assertEqual([v async for v in decode(events(p),p,usage)],['{','}'])
            self.assertEqual(usage['cost_nanousd'],p.input_price*1125+p.cached_price*1000+80*p.output_price)
            self.assertLessEqual(usage['cost_nanousd'],1000*p.reserve(2000))

    async def test_wrong_or_incomplete(self):
        p=PROFILES['luna']
        for opts in [{'tier':'default'},{'finish':False},{'checked':'different'}]:
            with self.subTest(opts=opts), self.assertRaises(ResponseError):
                [v async for v in decode(events(p,**opts),p,{})]

    async def test_no_dispatch_without_reservation(self):
        client=Responses('unused')
        def reject(*args):
            raise ValueError('LIMIT')
        with patch.object(client,'_post') as post, self.assertRaises(ValueError):
            [v async for v in client.generate(b'{}',PROFILES['sol'],{},reject)]
        post.assert_not_called()

    def test_bad_cache_counts(self):
        with self.assertRaises(ValueError):
            PROFILES['terra'].price(dict(input_tokens=8,cached_input_tokens=8,cache_write_tokens=1,output_tokens=1))

    def test_env(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'.env.openai'
            sample='sk-'+('x'*30)
            p.write_text('OPENAI_API_KEY='+sample+'\n')
            p.chmod(0o600)
            self.assertEqual(load_key(p),sample)
            link=Path(d)/'link'
            link.symlink_to(p)
            with self.assertRaises(OSError):
                load_key(link)
            p.chmod(0o644)
            with self.assertRaises(ValueError):
                load_key(p)

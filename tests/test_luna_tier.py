"""配信原稿の比較は、配信DB、実際の認証や外部通信を使わずに検査する。"""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock

from ravora.conversation import reply_reservation
from ravora.desk_decision import Cue, Decision
from ravora.desk_tier import reviewed
from ravora.luna_transport import PROFILE, TIER_PROFILE, WebSocket
from ravora.openai_voice import ResponseError
from ravora.providers import compact_inquiry_body

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from luna_tier_cases import Example, LIMIT


def example():
    fixed = Decision('B', ('手軽さが大事だね。',))
    cue = Cue('tier', 'みかん', '次は、みかん。', ('S', 'A', 'B', 'C', 'F'), fixed,
              theme='おやつ', rule='片手で食べられるか', ask_listener=False)
    amount = reply_reservation(len(compact_inquiry_body(*cue.request(), LIMIT, .65)), LIMIT)
    return Example(1, cue, fixed, {}, ({'reserved': amount},), 2., 0., 0.)


class SimulatedAPI:
    def __init__(self, *, fit=True, fail=False):
        self.fit = fit
        self.fail = fail
        self.stages = []

    async def generate(self, wire, profile, usage, reserve):
        data = json.loads(json.loads(wire)['input'][1]['content'][0]['text'])
        reserve(len(wire) + 24, profile.output_limit, 1)
        self.stages.append(data['action'])
        if self.fail:
            raise TimeoutError()
        usage.update(input_tokens=1000, output_tokens=100, total_tokens=1100, thought_tokens=0,
                     cached_input_tokens=0, cache_write_tokens=0, cache_write_reported=True,
                     rpc_attempts=1, service_tier=profile.tier, response_model=profile.model)
        usage['cost_nanousd'] = profile.price(usage)
        if data['action'] == 'tier':
            answer = draft()
        else:
            answer = dict(fit=self.fit, edits=[], extra='', question='')
        yield json.dumps(answer, ensure_ascii=False)


def draft():
    return dict(rank='A', before='房を分ければ、片手でも食べやすいね。',
                after='皮をむく時だけは両手を借りようかな。', question='')




class WireContract(unittest.IsolatedAsyncioTestCase):
    async def test_voice_and_broadcast_cannot_exchange_limits_or_conversation(self):
        self.assertEqual((PROFILE.output_limit, TIER_PROFILE.output_limit), (400, 1200))
        for profile, other in ((PROFILE, TIER_PROFILE), (TIER_PROFILE, PROFILE)):
            valid = dict(type='response.create', model=profile.model, service_tier=profile.tier,
                         max_output_tokens=profile.output_limit, reasoning={'effort': profile.effort}, store=False)
            for delta in (dict(max_output_tokens=other.output_limit), dict(store=True),
                          dict(previous_response_id='abc'), dict(conversation='def'), dict(service_tier='default'),
                          dict(model='different'), dict(reasoning={'effort': 'low'})):
                client = WebSocket('unused')
                client.connect = AsyncMock()
                send = Mock()
                stream = client.generate(json.dumps(dict(valid, **delta)), profile, {}, send)
                with self.subTest(delta=delta), self.assertRaisesRegex(ResponseError, 'WS_UNEXPECTED_CONTEXT'):
                    await anext(stream)
                send.assert_not_called()
                self.assertFalse(client.busy)

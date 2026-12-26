"""認証情報・外部通信・実音声を使わないLuna Fastの契約。"""
import asyncio
from contextlib import aclosing
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from ravora.luna_transport import chat_stream, PROFILE, WebSocket
from ravora.luna_voice import Selection, build, ends_topic, request, wait_for_first_text
from ravora.openai_voice import ResponseError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))


def answer(text):
    return json.dumps(dict(acting='warm', public_output=dict(
        speech=text, expression='joy', motion='nod'), delivery='plain'), ensure_ascii=False)


class Japanese(unittest.TestCase):
    def test_correction_is_user_data_and_only_once(self):
        first = 'どこか出かけよう。'
        last = 'やっぱり今日はやめようか。'
        text = first + ' ' + last
        prompt, parts, output = request(text, last)
        for part in (first, last):
            self.assertNotIn(part, prompt)
            self.assertEqual(parts[0].count(part), 1)
        self.assertEqual(list(json.loads(parts[0]).values()), [first, last])
        self.assertEqual(output['propertyOrdering'][-1], 'delivery')
        with self.assertRaises(ValueError):
            request(text, first)

    def test_closing_only_when_last_request(self):
        self.assertTrue(ends_topic('あと一つ。 この続きはやめて。'))
        self.assertTrue(ends_topic('この話、もうここまでにしよう。'))
        self.assertTrue(ends_topic('あと一つ。 この続きを聞くのは やめとこうか。'))
        for text in ('この話をやめないで。', 'この話はやめよう。別の話を聞いて。',
                     '「この話はやめよう」と言って。', '好きな映画の続きを聞きたい',
                     'この話のあと、夜ふかしをやめよう。', 'その件なら入力をやめてください。',
                     '実は昨日、コーヒーをやめて。', '続きはやめてほしくない。'):
            self.assertFalse(ends_topic(text), text)

    def test_only_a_final_restore_request_sets_the_local_instruction(self):
        def prompt(last):
            return request('少し急ぎすぎたかな。 ' + last, last)[0]
        clause = '相手が示した範囲'
        self.assertIn(clause, prompt('今の箇所だけ 元に戻してくれる？'))
        for other in ('元に戻してほしくない。', '元に戻して、は例文。', '元に戻してから何が起きた？',
                      '元に戻して。いや、このままでお願い。', '「元に戻して」と頼まれた。'):
            self.assertNotIn(clause, prompt(other))

    def test_variable_delay_uses_only_time_already_elapsed(self):
        self.assertEqual([wait_for_first_text(n) for n in (0, 50, 249.7, 352, 389, 2400)],
                         [700, 700, 550, 448, 430, 430])
        for n in (True, '100', -1, 60_000, float('inf'), float('nan')):
            with self.assertRaisesRegex(ValueError, 'INVALID_VOICE_AGE'):
                wait_for_first_text(n)

    def test_same_text_and_model_across_protocols(self):
        text = 'あ' * 138 + '。まだ続きそうだった？'
        data = [json.loads(build(r, text)) for r in ('responses', 'ws', 'chat')]
        a, w, c = data
        for d in data:
            self.assertFalse(d['store'])
            self.assertEqual((d['model'], d['service_tier']), ('gpt-6-luna', 'fast'))
        self.assertEqual(w.pop('type'), 'response.create')
        self.assertTrue(a.pop('stream'))
        self.assertEqual(a, w)
        self.assertEqual(c['reasoning_effort'], 'none')
        self.assertEqual(a['input'][0], c['messages'][0])
        self.assertEqual(a['input'][1]['content'][0]['text'], c['messages'][1]['content'][0]['text'])
        fmt = a['text']['format']
        self.assertEqual(c['response_format']['json_schema']['schema'], fmt['schema'])
        self.assertEqual(list(fmt['schema']['properties']), ['acting', 'public_output', 'delivery'])
        with self.assertRaises(ValueError):
            build('untrusted', text)


def events(*values):
    async def emit():
        for v in values:
            yield v
    return emit()


class Protocol(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.start = dict(id='x', model=PROFILE.model, service_tier='fast',
                          choices=[dict(index=0, delta=dict(content='はい。'))])
        self.stop = dict(id='x', choices=[dict(index=0, delta={}, finish_reason='stop')])
        self.cost = dict(id='x', choices=[], usage=dict(
            prompt_tokens=400, completion_tokens=22, total_tokens=422,
            prompt_tokens_details=dict(cached_tokens=100, cache_write_tokens=200)))

    async def test_chat(self):
        u = {}
        rows = events(self.start, self.stop, self.cost)
        self.assertEqual([s async for s in chat_stream(rows, PROFILE, u)], ['はい。'])
        self.assertEqual(u['cost_nanousd'], 94000)
        self.assertTrue(u['cache_write_reported'])

    async def test_chat_rejects_truncation_mixed_requests_missing_usage(self):
        for rows in [(self.start, self.stop), (self.start, self.cost),
                     (self.start, dict(self.stop, id='other'), self.cost),
                     (dict(self.start, service_tier='default'), self.stop, self.cost),
                     (self.start, dict(choices=[dict(index=0, delta={'refusal': 'x'})]))]:
            with self.subTest(rows=rows), self.assertRaises(ResponseError):
                [s async for s in chat_stream(events(*rows), PROFILE, {})]

    async def test_ws_id(self):
        class Socket:
            async def recv(self):
                return '{"type":"response.completed","stream_id":"other"}'
        ws = WebSocket('unused')
        ws.connection = Socket()
        with self.assertRaisesRegex(ResponseError, 'WS_STREAM_MISMATCH'):
            [e async for e in ws._events('target')]


class Scripted:
    def __init__(self, text, *, initial=None, tail=None, bad=False):
        self.text, self.initial, self.tail, self.bad = text, initial, tail, bad
        self.started = asyncio.Event()
        self.sent = 0

    async def generate(self, body, profile, usage, before):
        before(len(body), profile.output_limit, 1)
        self.sent += 1
        self.started.set()
        if self.initial:
            await self.initial.wait()
        wire = answer(self.text)
        yield wire[:1]
        if self.tail:
            await self.tail.wait()
        yield wire[1:]
        if self.bad:
            raise ResponseError('OPENAI_TRUNCATED')
        usage.update(rpc_attempts=1, cost_nanousd=180000, response_model=profile.model,
                     input_tokens=720, output_tokens=36, total_tokens=756, cached_input_tokens=0)


class RaceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.release = asyncio.Event()
        self.authorized = []
        self.finished = []
        self.active = True

    def create(self, slow, backup, text='今何時？'):
        routes = dict(responses=slow, chat=backup)
        return Selection(routes, {k: build(k, text) for k in routes}, text, hedge_ms=250)

    def authorize(self, a, *args):
        if not self.active:
            raise asyncio.CancelledError
        self.authorized.append(a.route)

    def settle(self, a):
        self.finished.append((a.route, a.error))

    async def collect(self, race):
        async with aclosing(race.stream(self.authorize, self.settle)) as stream:
            return ''.join([v async for v in stream])

    async def test_fast_primary_never_dispatches_a_backup(self):
        primary, backup = Scripted('一番。'), Scripted('二番。')
        race = self.create(primary, backup)
        self.assertEqual(await self.collect(race), answer(primary.text))
        await race.drain()
        self.assertEqual(self.authorized, ['responses'])
        self.assertFalse(backup.sent)
        with self.assertRaises(RuntimeError):
            await self.collect(race)

    async def test_faster_backup_only_one_result_both_charged(self):
        slow, quick = Scripted('前。', initial=self.release), Scripted('別。')
        race = self.create(slow, quick)
        actual = await asyncio.wait_for(self.collect(race), 2)
        self.assertEqual(actual, answer(quick.text))
        self.assertEqual(self.finished, [('chat', '')])
        self.assertEqual(self.authorized, ['responses', 'chat'])
        self.release.set()
        await race.drain()
        self.assertEqual(sum(r.usage['cost_nanousd'] for r in race.attempts), 360000)
        self.assertEqual(len(self.finished), 2)
        self.assertEqual(race.winner.route, 'chat')

    async def test_faster_backup_must_be_valid(self):
        good = Scripted('本命。', initial=self.release)
        bad = Scripted('動作中。', bad=True)
        race = self.create(good, bad)
        task = asyncio.create_task(self.collect(race))
        await asyncio.wait_for(bad.started.wait(), 2)
        self.release.set()
        self.assertEqual(await task, answer(good.text))
        await race.drain()
        self.assertEqual(race.winner.route, 'responses')
        self.assertIn(('chat', 'OPENAI_TRUNCATED'), self.finished)

    async def test_first_delta_disables_timer_and_never_mixes_text(self):
        primary, backup = Scripted('先に始めた。', tail=self.release), Scripted('送り直し。')
        race = self.create(primary, backup)
        task = asyncio.create_task(self.collect(race))
        await asyncio.wait_for(primary.started.wait(), 1)
        await asyncio.sleep(.30)
        self.release.set()
        self.assertEqual(await task, answer(primary.text))
        self.assertFalse(backup.sent)

    async def test_voice_resumed_before_delay(self):
        primary, backup = Scripted('前。', initial=self.release), Scripted('別。')
        race = self.create(primary, backup)
        task = asyncio.create_task(self.collect(race))
        await asyncio.wait_for(primary.started.wait(), 1)
        self.active = False
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        self.assertFalse(backup.sent)
        self.assertEqual(self.authorized, ['responses'])

    async def test_no_blind_resend_on_provider_error(self):
        primary, backup = Scripted('不完全。', bad=True), Scripted('別。')
        race = self.create(primary, backup)
        with self.assertRaisesRegex(ResponseError, 'OPENAI_TRUNCATED'):
            await self.collect(race)
        self.assertEqual(self.authorized, ['responses'])
        self.assertFalse(backup.sent)

    async def test_primary_text_during_backup_connection_skips_charge(self):
        connecting, connected = asyncio.Event(), asyncio.Event()
        tail = asyncio.Event()

        class SlowConnection(Scripted):
            async def generate(self, *args):
                connecting.set()
                await connected.wait()
                async for part in super().generate(*args):
                    yield part

        primary = Scripted('主。', initial=self.release, tail=tail)
        backup = SlowConnection('予備。')
        race = self.create(primary, backup)
        task = asyncio.create_task(self.collect(race))
        await asyncio.wait_for(connecting.wait(), 2)
        self.release.set()
        await asyncio.sleep(0)
        self.assertTrue(race.attempts[0].first)
        connected.set()
        await asyncio.wait_for(race._tasks[1], 1)
        tail.set()
        self.assertEqual(await asyncio.wait_for(task, 1), answer('主。'))
        await race.drain()
        self.assertEqual(self.authorized, ['responses'])
        self.assertEqual([a.route for a in race.dispatched], ['responses'])
        self.assertFalse(backup.sent)

    async def test_no_payload_before_budget_and_no_hidden_retries(self):
        class BadTransport:
            async def generate(self, body, profile, usage, before):
                if repeated:
                    before(1, 1, 1)
                    before(1, 1, 1)
                yield answer('不正。')

        for repeated, code in ((False, 'MISSING_DISPATCH'), (True, 'REPEATED_ATTEMPT')):
            race = self.create(BadTransport(), Scripted('予備。'))
            with self.assertRaisesRegex(ResponseError, code):
                await self.collect(race)
        self.assertEqual(self.authorized, ['responses'])

    async def test_no_auth_no_wire(self):
        slow, backup = Scripted('前。'), Scripted('別。')
        self.active = False
        with self.assertRaises(asyncio.CancelledError):
            await self.collect(self.create(slow, backup))
        self.assertEqual(slow.sent + backup.sent, 0)

    async def test_stop_blocks_invitation_before_synthesis(self):
        bad = Scripted('もちろん、聞くよ。話せる範囲で大丈夫。')
        race = self.create(bad, Scripted('違う。'), '聞いてくれる？ この話はやめて。')
        actual = await self.collect(race)
        self.assertTrue(race.winner.guarded)
        self.assertNotIn('聞くよ', actual)
        self.assertIn('ここまで', actual)


class TransportEnd(unittest.IsolatedAsyncioTestCase):
    async def test_sse_done_does_not_leave_last_chunk_on_the_connection(self):
        # 最終空行と0長チャンクが別のTCPパケットで届く場合も次の要求に混ぜない。
        from ravora.luna_transport import Chat
        from http.client import HTTPResponse
        import socket
        packet = b'data: {"type":"ok"}\n\ndata: [DONE]\n'
        a, b = socket.socketpair()
        with a, b:
            a.settimeout(2)
            b.sendall(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n' +
                      b'%x\r\n' % len(packet) + packet + b'\r\n')
            client = Chat('unused')
            resp = HTTPResponse(a)
            resp.begin()
            with patch.object(client, '_post', return_value=resp):
                stream = client._events(b'')
                self.assertEqual(await anext(stream), {'type': 'ok'})
                task = asyncio.create_task(anext(stream, None))
                await asyncio.sleep(.03)
                b.sendall(b'1\r\n\n\r\n0\r\n\r\n')
                self.assertIsNone(await task)
            b.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok')
            again = HTTPResponse(a)
            again.begin()
            self.assertEqual(again.read(), b'ok')
            again.close()




class LaneTests(unittest.IsolatedAsyncioTestCase):
    async def test_independent_turns_do_not_exhaust_named_lanes(self):
        class Socket:
            def __init__(self):
                self.bodies = []

            async def send(self, message):
                body = json.loads(message)
                self.bodies.append(body)
                result = dict(status='completed', id=str(len(self.bodies)), model=PROFILE.model,
                              service_tier='fast', usage=dict(input_tokens=100, total_tokens=106, output_tokens=6))
                self.events = iter([dict(type='response.created', response={'id':result['id']}),
                                    dict(type='response.output_text.delta', delta='a'),
                                    dict(type='response.output_text.done', text='a'),
                                    dict(type='response.completed', response=result)])

            async def recv(self):
                return json.dumps(dict(next(self.events), stream_id=self.bodies[-1]['stream_id']))

            async def close(self):
                pass
        conn = WebSocket('unused')
        sock = conn.connection = Socket()
        with patch.object(conn, 'connect'):
            for i in range(40):
                u = {}
                body = build('ws', '質問'+str(i))
                self.assertEqual([s async for s in conn.generate(body, PROFILE, u, lambda *_: None)], ['a'])
                self.assertEqual(u['connection_request'], i+1)
        self.assertEqual(len({b['stream_id'] for b in sock.bodies}), 1)
        self.assertFalse(any('previous_response_id' in b or 'conversation' in b or b['store']
                             for b in sock.bodies))

    async def test_error_only_keeps_safe_reason(self):
        class Socket:
            async def recv(self):
                return json.dumps({'type':'error', 'error':{
                    'code':'websocket_stream_limit_reached', 'message':'private response text'}})
        ws = WebSocket('unused')
        ws.connection = Socket()
        with self.assertRaisesRegex(ResponseError, '^WEBSOCKET_STREAM_LIMIT_REACHED$'):
            await anext(ws._events('ray_voice'))

    async def test_no_stale_reply_on_same_lane(self):
        class Socket:
            def __init__(self):
                self.events = iter(['{"type":"response.created","response":{"id":"current"}}',
                                    '{"type":"response.completed","response":{"id":"stale"}}'])
            async def recv(self):
                return next(self.events)
        ws = WebSocket('unused')
        ws.connection = Socket()
        with self.assertRaisesRegex(ResponseError, 'WS_RESPONSE_MISMATCH'):
            [v async for v in ws._events('ray_voice')]

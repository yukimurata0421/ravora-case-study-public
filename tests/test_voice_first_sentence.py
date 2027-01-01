"""Lunaの一文目の先行合成。録音・外部接続・GPUを使わない。"""
import asyncio
from dataclasses import replace
import json
import unittest
from unittest.mock import Mock, patch
import uuid

from ravora.fast_voice import FastVoiceSession
from ravora.host_pipeline import PhrasePause, VoiceLead
from ravora.host_reply import HostReply
from ravora.local_voice import IrodoriStream, PrivateHead
from test_host_pipeline import sound
import test_luna_console as console


class Prefix(unittest.TestCase):
    def test_private_speech_limit_applies_to_the_whole_wire_before_playback(self):
        from ravora.voice_clauses import request_focus, OWNER_SPEECH_CHARS
        from ravora.ray_character import CharacterError
        from ravora.luna_voice import request
        from ravora.llm.openai.voice import build
        question = 'どの機種が良いの？'
        def speech_schema(form):
            return form['properties']['public_output']['properties']['speech']
        def decoder(limit=1000):
            return HostReply(None,limit,kanon=True,focus=True,source=question)
        def document(speech):
            return json.dumps(dict(acting='warm',public_output=dict(speech=speech,expression='neutral',
                motion='none'),delivery='plain'),ensure_ascii=False)
        self.assertEqual(OWNER_SPEECH_CHARS, 96)
        with request_focus(True, short_lead=True):
            for focus in (True,False):
                spec = request(question, focus=focus)[2]
                self.assertEqual(speech_schema(spec)['maxLength'],96)
            self.assertNotIn('maxLength',speech_schema(request(question, acting=False)[2]))
            body = json.loads(build(question,'ja-JP',host=True,acting=True,classify=True,focus=True))
            self.assertEqual(speech_schema(body['text']['format']['schema'])['maxLength'],96)
            self.assertEqual(decoder(80).limit,80)
            for size in (96,97,218):
                speech = '私なら青い方を選ぶよ。'.ljust(size-1, 'あ') + '。'
                wire = document(speech)
                reply = decoder()
                if size == 96:
                    self.assertEqual(reply.closed_speech(wire),speech)
                    self.assertEqual(json.loads(reply.expand(wire))['public_output']['speech'],speech)
                else:
                    with self.assertRaises(CharacterError):
                        reply.closed_speech(wire)
                    self.assertIsNone(reply.local_speech)
                    with self.assertRaises(CharacterError):
                        decoder().expand(wire)
        self.assertEqual(decoder().limit,1000)
        self.assertNotIn('maxLength',speech_schema(request(question)[2]))

    def test_owner_can_warm_a_predicate_but_must_match_the_closed_part(self):
        from ravora.voice_clauses import request_focus
        from ravora.spoken_language import japanese_reply_parts
        from ravora.luna_voice import output_style
        reply = HostReply(None,120,kanon=True,source='何色が好き？')
        opener = '{"acting":"warm","public_output":{"speech":"'
        head = '私は青が好きよ、'
        tail = '海みたいな青。'
        old = output_style(True,False)
        for enabled,short in ((False,True),(True,False)):
            with request_focus(enabled,short_lead=short):
                self.assertIsNone(reply.sentence_prefix(opener+head))
                self.assertEqual(output_style(True,False), old)
        with request_focus(True,short_lead=True):
            self.assertIn('具体的な答え', output_style(True,False,owner_reference=True))
            self.assertNotIn('16〜26', output_style(True,False))
            self.assertEqual(reply.sentence_prefix(opener+head),(head,'warm'))
            self.assertEqual(reply.sentence_prefix(opener+head+tail),(head,'warm'))
            self.assertEqual(japanese_reply_parts(head+tail, spoken_host=True),[head,tail])
            for postfix in ('海。','って言って。','けど違うかも。'):
                self.assertEqual(japanese_reply_parts(head+postfix, spoken_host=True),[head+postfix])
            for fragment in ('そうなんだね、','一番目は赤、','金曜の夜なら、','「私は青が好きよ、',
                             'えっと、','その答えが違うなら、','右側に1、','私の話では、'):
                self.assertIsNone(reply.sentence_prefix(opener+fragment))
            self.assertFalse(reply.preview or reply.original or reply.acting or reply.local_speech)
        self.assertEqual(output_style(True,False),old)
        self.assertIsNone(reply.sentence_prefix(opener+head))

    def test_any_character_split_with_long_delivery_and_escaped_speech(self):
        sentence = '金曜は二時間の延長よ。'
        for ascii_only in (False, True):
            reply = HostReply(None,120,kanon=True,source='図書館の話です。'*15,focus=True)
            raw = json.dumps(dict(delivery='plain',acting='warm',
                                  public_output={'speech':sentence+'仕事帰りでも寄れるね。'}),
                             ensure_ascii=ascii_only)
            cut = raw.index(json.dumps(sentence,ensure_ascii=ascii_only)[1:-1])
            punct = cut + len(json.dumps(sentence,ensure_ascii=ascii_only)[1:-1])
            for j in range(len(raw)):
                prefix = reply.sentence_prefix(raw[:j])
                if j < punct:
                    self.assertIsNone(prefix)
                if j == punct or prefix is not None:
                    self.assertEqual(prefix,(sentence,'warm'))
            self.assertIsNone(reply.sentence_prefix(raw))
            self.assertFalse(reply.local_speech or reply.preview or reply.acting)

    def test_no_mutation_or_partial_escape(self):
        reply = HostReply(None,120,kanon=True,source='箱には何て書く？',focus=True)
        wire = '{"acting":"warm","public_output":{"speech":"取扱注意ね。'
        self.assertEqual(reply.sentence_prefix(wire), ('取扱注意ね。','warm'))
        self.assertEqual(reply.sentence_prefix(wire+'箱には'), ('取扱注意ね。','warm'))
        self.assertFalse(reply.acting or reply.local_speech or reply.original)
        for suffix in ['"', '\\', '\\uD800','\\u12','{','\\n']:
            self.assertIsNone(reply.sentence_prefix(wire+suffix))
        for text in ['なるほど。','「取扱注意。」','まずはね、','うん。', 'public_output。']:
            self.assertIsNone(reply.sentence_prefix(wire.replace('取扱注意ね。',text)))
        self.assertIsNone(reply.sentence_prefix(wire.replace('warm','private')))
        self.assertEqual(reply.closed_speech(wire+'箱に書くの。"'), '取扱注意ね。箱に書くの。')
        self.assertIsNone(reply.sentence_prefix(wire))

    def test_no_option_or_cloud(self):
        wire = '{"acting":"warm","public_output":{"speech":"書いてみましょう。'
        reply = HostReply(None,120,kanon=True)
        reply.options = {'1','2'}
        self.assertIsNone(reply.sentence_prefix(wire))
        self.assertIsNone(HostReply(None,120).sentence_prefix(wire))


class Local:
    sample_rate = 24000
    def __init__(self):
        self.ready = asyncio.Event()
        self.orders = []
        self.closed = []

    async def stream_styled(self, text, acting):
        self.ready.set()
        self.orders.append((text,acting))
        try:
            yield (b'12' if text=='取扱注意ね。' else b'34')*2400
        finally:
            self.closed.append(text)


class LocalStream(unittest.IsolatedAsyncioTestCase):
    async def test_only_one_private_packet_and_exactly_one_first_sentence(self):
        calls = []
        class Parts(Local):
            async def stream_styled(self, text, acting):
                for k in range(3):
                    calls.append((text,acting,k))
                    yield bytes([k+1])*16

        voice = IrodoriStream(Parts())
        text = '夕方からね。'
        head = PrivateHead(voice,text,'warm',77,lambda:True)
        await asyncio.wait_for(asyncio.shield(head.task), 1)
        self.assertEqual(calls,[(text,'warm',0)])
        self.assertFalse(head.used)
        self.assertEqual(head.take(),77)
        chosen = voice.with_head(head).with_acting(lambda:'warm')
        audio = [x async for x in chosen._part(text)]
        self.assertTrue(head.used)
        self.assertEqual(audio,[bytes([i])*16 for i in (1,2,3)])
        self.assertEqual(calls,[(text,'warm',i)for i in range(3)])
        self.assertIsNone(chosen._head)
        await head.close()

    async def test_never_carries_voice_samples_across_workers(self):
        old,new = Local(),Local()
        line = '取扱注意ね。'
        head = PrivateHead(IrodoriStream(old),line,'warm',24,lambda:True)
        await asyncio.wait_for(old.ready.wait(),1)
        self.assertEqual(head.take(),24)
        chosen = IrodoriStream(new).with_head(head).with_acting(lambda:'warm')
        self.assertEqual(len([x async for x in chosen._part(line)]),1)
        self.assertFalse(head.used)
        self.assertEqual(old.closed, [line])
        self.assertEqual(new.orders, [(line,'warm')])
        await head.close()

    async def test_cancellation_before_validation_closes_call_once(self):
        local, store = Local(), Mock()
        head = PrivateHead(IrodoriStream(local),'取扱注意ね。','warm',47,lambda:True)
        await asyncio.wait_for(local.ready.wait(),1)
        await head.close(store)
        await head.close(store)
        self.assertFalse(head.used)
        store.call_state.assert_called_once_with(47,'outcome_unknown')
        self.assertEqual(local.closed,['取扱注意ね。'])

    async def test_already_replaced_turn_never_enters_the_worker(self):
        local, store = Local(), Mock()
        head = PrivateHead(IrodoriStream(local),'取扱注意ね。','warm',48,lambda:False)
        with self.assertRaises(asyncio.CancelledError):
            await head.task
        self.assertFalse(local.ready.is_set() or head.used)
        await head.close(store)
        store.call_state.assert_called_once_with(48,'outcome_unknown')

    async def test_changed_part_or_acting_discards_private_packet(self):
        for line, acting in [('違うわね。','warm'), ('取扱注意ね。','normal')]:
            local = Local()
            voice = IrodoriStream(local)
            head = PrivateHead(voice,'取扱注意ね。','warm',42,lambda:True)
            await local.ready.wait()
            self.assertEqual(head.take(),42)
            chosen = voice.with_head(head).with_acting(lambda:acting)
            packets = [packet async for packet in chosen._part(line)]
            await head.close()
            self.assertEqual(len(packets),1)
            self.assertEqual(local.orders,[('取扱注意ね。','warm'), (line,acting)])
            self.assertEqual(len(local.closed),2)
            self.assertIsNone(voice._head)


class EndToEnd(unittest.IsolatedAsyncioTestCase):
    setUp = console.Voice.setUp
    tearDown = console.Voice.tearDown
    calls = console.Voice.calls

    async def trial(self, *, draft=False, invalid=False, cancel=False, enabled=True):
        local = Local()
        edge = console.Client()
        edge.local_speech = lambda language: IrodoriStream(local)
        edge.luna = self.luna
        self.luna.first_sentence = enabled
        sent, audio = [], []
        async def send(message):
            sent.append(message)
        async def pcm(token, data):
            audio.append(data)
        async def reaction(controller, text):
            return {'reaction':'neutral'},{}
        self.enterContext(patch('ravora.early_reaction.EarlyReactions._classify',reaction))
        self.enterContext(patch('ravora.voice_activity.speech_model',return_value=None))
        gate, arrived = asyncio.Event(), asyncio.Event()
        first, rest = '取扱注意ね。','箱に書くの。'
        self.ws.outputs = [dict(acting='warm', **console.answer(first+rest),delivery='plain')]
        original = self.ws.generate
        async def chunks(*args):
            async for raw in original(*args):
                end = raw.index(first) + len(first)
                yield raw[:end]
                arrived.set()
                await gate.wait()
                yield raw[end:].replace('"joy"', '"invalid"') if invalid else raw[end:]
        self.ws.generate = chunks
        cfg=replace(self.cfg,voice_cohost_preview=draft,voice_speculative=draft,voice_local_overlap=True)
        s = FastVoiceSession(cfg,self.db,self.root,edge,send,pcm)
        self.addAsyncCleanup(s.close)
        uid=uuid.uuid4().hex
        await s.start_audio(uid,'ja-JP',end_mode='manual')
        for _ in range(88 if draft else 10):
            await s.audio_chunk(uid,sound(100))
            await asyncio.sleep(.002)
        if draft:
            await edge.notify(dict(kind='stt_partial',text=edge.text,stability=.9))
            for _ in range(12):
                await s.audio_chunk(uid,bytes(3200))
                await asyncio.sleep(.002)
        else:
            await s.end_audio(uid)
        await asyncio.wait_for(arrived.wait(),3)
        try:
            if enabled:
                await asyncio.wait_for(local.ready.wait(),2)
                self.assertEqual(local.orders,[(first,'warm')])
            else:
                await asyncio.sleep(.03)
                self.assertFalse(local.orders)
            self.assertFalse(audio)
            self.assertFalse(any(m['kind'] in ('text','character_action') for m in sent))
            if cancel:
                await asyncio.wait_for(s.cancel(),2)
        finally:
            gate.set()
        if draft and not cancel:
            await s.end_audio(uid)
        if not cancel:
            await asyncio.wait_for(s.task,4)
        if cancel or invalid:
            self.assertFalse(audio)
            self.assertIn(s.phase,('cancelled','failed'))
        else:
            self.assertEqual(s.phase,'generated',[m.get('code') for m in sent])
            self.assertEqual(b''.join(audio), b'12'*2400+b'34'*2400)
            self.assertEqual(local.orders,[(first,'warm'),(rest,'warm')])
            self.assertEqual(self.calls(),[('voice_draft' if draft else 'voice_reply','accepted',1)])
        self.assertEqual(len(self.ws.requests),1)
        self.assertEqual(len(local.closed),len(local.orders))

    async def test_main(self):
        await self.trial()

    async def test_draft(self):
        await self.trial(draft=True)

    async def test_disabled(self):
        await self.trial(enabled=False)

    async def test_invalid_tail(self):
        await self.trial(invalid=True)

    async def test_interruption(self):
        await self.trial(cancel=True)


class Early(unittest.IsolatedAsyncioTestCase):
    async def preview(self, text, *, quiet=60, active=True, prefix='', prepare_only=False):
        lead = VoiceLead(None, adaptive=True, incremental=True)
        lead.latest = dict(text=text, segment_final=False)
        self.addAsyncCleanup(lead.close)
        pause = PhrasePause()
        pause.feed(3000, True, 80)
        pause.feed(3000+quiet, False, quiet)
        async def prepare(message, estimate):
            return message
        lead.preview(text,3000+quiet,quiet,prepare,pause,early=active,snapshot=True,prefix=prefix,
                     prepare_only=prepare_only)
        return lead, pause

    async def test_waiting_for_the_next_phrase_only_prepares_a_revocable_answer(self):
        for text, prefix in [('地元の名物はカニらしい。',''), ('車の話で。窓は開くかな？','車の話で。')]:
            lead, pause = await self.preview(text, quiet=240, prefix=prefix, prepare_only=True)
            self.assertTrue(lead.prepare_only)
            self.assertEqual(await lead.draft, text)
            pause.feed(3340, True, 100)
            lead.checkpoint(pause,3340,self.fail)
            self.assertIsNone(lead.binding)
            self.assertIsNone(lead.take(text,None))

    async def test_preparation_keeps_private_and_correction_guards(self):
        for text in ('住所を教えて？','待って、それは違う。','「これがあるよ」','三個じゃなくて五個。'):
            lead, _ = await self.preview(text,quiet=320,prepare_only=True)
            self.assertIsNone(lead.binding)
        for options in (dict(quiet=239),dict(quiet=260, prefix='別の話'),dict(quiet=350,active=False)):
            lead, _ = await self.preview('昔の車のことなんだよね。',prepare_only=True,**options)
            self.assertIsNone(lead.binding)

    async def test_ready_question_does_not_close_gate_or_survive_speech(self):
        q='今日のニュースは何だった？'
        lead, pause=await self.preview(q)
        self.assertFalse(pause.active)
        self.assertTrue(lead.draft)
        self.assertEqual(await lead.draft,q)
        self.assertEqual(lead.metrics['draft_quiet_ms'],60)
        pause.feed(3080,True,20)
        lead.checkpoint(pause,3080,self.fail)
        self.assertIsNone(lead.binding)
        self.assertEqual(lead.metrics['draft_result'],'voice_resumed')
        self.assertIsNone(lead.take(q,None))

    async def test_weak_unsafe_changed_or_quoted_holds(self):
        for text in ['いま調べているんだけど','「答えてくれる？」','住所を教えて？','待って、話を聞いて？','ええと','それじゃなくて次をお願い？']:
            lead, _ = await self.preview(text)
            self.assertIsNone(lead.draft, text)
        for kw in [dict(quiet=40),dict(active=False),dict(prefix='続き')]:
            lead, _=await self.preview('今日のニュースは何だった？',**kw)
            self.assertIsNone(lead.draft)

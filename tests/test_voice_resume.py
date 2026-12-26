"""音声の再開は認識・応答生成・再生完了のどの順序でも旧応答を採用しない。"""
import asyncio
from array import array
from contextlib import asynccontextmanager
from dataclasses import replace
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from ravora.conversation import MemoryStore
from ravora.edge_grpc import EdgeError
from ravora.fast_voice import FastVoiceSession, SpeechEndpoint
from ravora.fast_voice_server import MockVoiceClients
from ravora.host_pipeline import PhrasePause, VoiceLead, continuation_request
from ravora.settings import ProviderSettings, SettingsError, load_settings
from ravora.voice_preset import apply_preset
from ravora.voice_resume import ReplyMonitor


# VADを持たない環境の疑似発話。低周波の定常音と区別できるよう強さを変える。
VOICE = array('h', (int((5000+2000*math.sin(2*math.pi*10*i/16000))*math.sin(2*math.pi*200*i/16000))
                    for i in range(1600))).tobytes()
QUIET = bytes(3200)
FIRST = '明日の行き先を一つ教えて。'
REST = 'やっぱり明日じゃなくて、明後日にして。'


class VoiceOptions(unittest.IsolatedAsyncioTestCase):
    def test_profile_does_not_enable_apis_or_change_budget(self):
        source = ProviderSettings(stt_monthly_audio_seconds=3650, monthly_reply_llm_usd=4)
        before = apply_preset(source, 'trial')
        after = apply_preset(source, 'responsive')
        self.assertFalse(before.voice_adaptive_preview or before.voice_resume)
        self.assertTrue(after.voice_adaptive_preview and after.voice_resume)
        self.assertEqual((after.voice_classify_delivery,after.voice_parallel_delivery),(True,True))
        self.assertEqual((after.stt_max_seconds, after.voice_stream_max_seconds,after.stt_timeout), (30,60,75))
        self.assertEqual((after.stt_monthly_audio_seconds,after.monthly_reply_llm_usd),(3650,4))
        self.assertFalse(after.stt_api_enabled or after.api_enabled)
        other = apply_preset(source, 'responsive_no_delivery')
        self.assertEqual(other,replace(after,voice_classify_delivery=False,voice_parallel_delivery=False))
        self.assertEqual(source,apply_preset(source,'configured'))
        with self.assertRaises(ValueError):
            apply_preset(source,'typo')
        with self.assertRaises(SettingsError):
            replace(source,voice_adaptive_preview=True).validate()
        with self.assertRaises(SettingsError):
            replace(source,voice_resume=1).validate()
        with tempfile.TemporaryDirectory() as tmp:
            env = load_settings(Path(tmp)/'env', environ={'RAVORA_VOICE_RESUME':'true'})
            self.assertTrue(env.public()['voice_resume'])

    async def test_only_a_complete_invitation_advances(self):
        before, after = VoiceLead(lambda _: ()), VoiceLead(lambda _: (),adaptive=True)
        self.addAsyncCleanup(before.close)
        self.addAsyncCleanup(after.close)
        pause = PhrasePause(120)
        for i in range(10):
            pause.feed(9900+10*i,True,10)
        pause.feed(10120, False, 10)
        for word in ('えーと待って。','理由をひとつ教えてくれる？'):
            for lead in (before,after):
                lead.observe(dict(text='これは今日の話です。'*11 + word, stability=.86),10120)
                lead.offer(10120,130,False,None,lambda *_:asyncio.sleep(0),pause=pause,update=True)
            self.assertIsNone(before.binding)
            self.assertEqual(bool(after.binding),word.endswith('？'))
        pause.feed(10140,True,10)
        after.checkpoint(pause,10140,lambda *_:None)
        self.assertIsNone(after.binding)
        self.assertEqual(after.metrics['draft_result'],'voice_resumed')

    async def test_tentative_imperative_waits_for_the_complete_question(self):
        lead = VoiceLead(lambda _: (), adaptive=True)
        self.addAsyncCleanup(lead.close)
        pause = PhrasePause(120)
        pause.feed(9900,True,10)
        pause.feed(10000,False,10)
        self.assertFalse(pause.active)
        prefix = 'この先に残したいことを整理したいです。'*6
        for tail in ('どこを残して。','ちょっと待ってくれる？','どこを残してくれる','どこを残してくれる？'):
            lead.observe(dict(text=prefix+tail,stability=.01),10000)
            lead.offer(10000,100,False,None,lambda *_:asyncio.sleep(0),pause=pause,update=True)
            self.assertEqual(bool(lead.binding),tail=='どこを残してくれる？')
        self.assertEqual(lead.metrics['adaptive_pause_ms'],100)
        pause.feed(10010,True,10)
        lead.checkpoint(pause,10010,lambda _:None)
        self.assertFalse(lead.binding)
        self.assertEqual(lead.metrics['draft_result'],'voice_resumed')

    async def test_unsettled_request_does_not_spend_a_draft_in_the_middle(self):
        lead = VoiceLead(lambda _: (), adaptive=True)
        self.addAsyncCleanup(lead.close)
        pause = PhrasePause(120)
        pause.feed(9900,True,100)
        pause.feed(10090,False,10)
        self.assertTrue(pause.active)
        for tail in ('どこを残して。','どれだけ作業して。','聞かせて。'):
            lead.observe(dict(text='作業について相談します。'*9+tail,stability=.01),10090)
            lead.offer(10090,190,False,None,lambda *_:asyncio.sleep(0),pause=pause,update=True)
            self.assertIsNone(lead.draft)

    async def test_unstable_verb_can_gain_a_suffix_without_spending_a_draft(self):
        prefix = '作業について相談します。'*9
        for tail in ('例のどこを残して。', '録画を戻してみて。', 'もう一度読んでみて。'):
            with self.subTest(tail=tail):
                lead = VoiceLead(lambda _: (), adaptive=True)
                self.addAsyncCleanup(lead.close)
                pause = PhrasePause(120)
                pause.feed(10000,True,100)
                pause.feed(10270,False,10)
                lead.observe(dict(text=prefix+tail,stability=.01),10100)
                for now in (10270,10370):
                    lead.offer(now,now-10000,False,None,lambda *_:asyncio.sleep(0),pause=pause)
                    self.assertIsNone(lead.draft)
                extended = prefix+tail[:-1]+'くれる？'
                lead.observe(dict(text=extended,stability=.01),10370)
                lead.offer(10370,370,False,None,lambda *_:asyncio.sleep(0),pause=pause,update=True)
                self.assertEqual(lead.binding[0],extended)
                self.assertEqual(lead.attempts,1)

    async def test_new_feedback_after_cancellation_with_a_quiet_ending(self):
        prefix = '作業について相談します。'*9
        lead = VoiceLead(lambda _: (), adaptive=True)
        self.addAsyncCleanup(lead.close)
        pause = PhrasePause(120)
        pause.feed(10000,True,10)
        def prepare(*_):
            return asyncio.sleep(0)
        lead.observe(dict(text=prefix+'聞いてくれる？',stability=.01),10100)
        lead.offer(10100,100,False,None,prepare,pause=pause,update=True)
        self.assertTrue(lead.binding)
        pause.feed(10200,True,10)
        lead.checkpoint(pause,10200,lambda _:None)
        pause.feed(10600,False,10)
        self.assertFalse(pause.active)
        lead.offer(10600,400,False,None,prepare,pause=pause)
        self.assertIsNone(lead.binding)  # 新しい言葉が届くまで使い直さない
        for text in ('ちょっと待って。','ちょっと早いよ。'):
            lead.observe(dict(text=prefix+text,stability=.01),10600)
            lead.offer(10600,400,False,None,prepare,pause=pause,update=True)
            self.assertEqual(bool(lead.binding),text.endswith('早いよ。'))
        self.assertEqual(lead.attempts,2)
        pause.feed(10610,True,10)
        lead.checkpoint(pause,10610,lambda _:None)
        self.assertIsNone(lead.binding)
        self.assertFalse(lead.replaceable(prefix+'別の続きだよ。'))

    def test_synthesis_waits_for_a_settled_ending(self):
        d = SpeechEndpoint(800,japanese=True,adaptive=True,preview=True)
        for i in range(10):
            d.observe_samples((i+1)*100,array('h', VOICE),0)
        for i in range(3):
            d.observe_samples(1100+100*i,array('h',QUIET),0)
        d.transcript(dict(text=FIRST,stability=.1),1300)
        self.assertFalse(d.can_prepare_voice(1300,FIRST))
        self.assertTrue(d.can_prepare_voice(1500,FIRST))
        self.assertFalse(d.can_prepare_voice(1500,REST))
        d.transcript(dict(text='ちょっと待って。',stability=.9),1450)
        self.assertFalse(d.can_prepare_voice(1500,d.interim))

    def test_only_the_new_request_can_unlock_an_early_continuation(self):
        for text in ('その話はやめて。', '追記しなくていい。続きはやめとこうか。',
                     'それは一旦止めよう。', 'そこだけ元に戻してくれる？',
                     '別の例で説明してもらえる？', '違う、二つ目を読んでください。'):
            self.assertTrue(continuation_request(text, stable=False), text)
        for text in ('', '。', 'て。', 'ちょっと待ってくれる？', '待ってもらえる？', 'まだ、ええと。',
                     'その話はやめよう。やっぱり。', '戻してくれたけど。', 'それじゃなくて、',
                     '「それは止めて」と言った。', '今の話を続けてもらえるかどうか。',
                     '先ほどのを戻して。', '聞かせて。', 'そこから先はやめないで。'):
            for stable in (True, False):
                self.assertFalse(continuation_request(text, stable=stable), text)
        self.assertFalse(continuation_request('そこだけ元に戻してくれる', stable=False))
        self.assertTrue(continuation_request('そこだけ元に戻してくれる', stable=True))

    def test_stop_request_requires_fresh_recognition_quiet_and_activity_end(self):
        joined = FIRST + ' この続きはやめようか。'
        for prefix, preview, enabled in ((FIRST,True,True),('',True,False),(FIRST,False,False)):
            ep = SpeechEndpoint(800, japanese=True, adaptive=True, preview=preview, prefix=prefix)
            ep.observe_pcm(1400, 1600*4000**2, 1600)
            ep.observe_pcm(1600, 0, 1600)
            ep.transcript(dict(text=joined, stability=.01), 1600)
            self.assertEqual(ep.resumed_request, enabled)
            self.assertFalse(ep.can_prepare_voice(1620, joined))
            self.assertEqual(ep.can_prepare_voice(1800, joined), enabled)
            self.assertIsNone(ep.end_reason(2300))
            ep.activity(dict(type='SPEECH_ACTIVITY_END',offset_ms=1650))
            self.assertIsNone(ep.end_reason(2249))
            self.assertEqual(ep.end_reason(2250), 'speech_activity_end' if enabled else None)
            ep.transcript(dict(text=joined+'いや、待って。',stability=.98), 2250)
            self.assertFalse(ep.resumed_request)
            self.assertIsNone(ep.end_reason(2460))
            ep.transcript(dict(text=joined, stability=.01), 2470)
            ep.observe_pcm(2490, 320*4000**2, 320)
            ep.observe_pcm(2790, 0, 1600)
            self.assertIsNone(ep.end_reason(3380))

    async def test_weak_tail_requires_a_prior_pause_and_recent_recognition(self):
        joined = FIRST + ' その話はやめよう。'
        for prior, heard, allowed in ((False,1500,False),(True,1499,False),(True,1500,True)):
            ep = SpeechEndpoint(800, japanese=True, adaptive=True, preview=True, prefix=FIRST)
            lead = VoiceLead(lambda _: (), adaptive=True)
            self.addAsyncCleanup(lead.close)
            if prior:
                ep.observe_pcm(1100, 1600*4000**2, 1600)
                ep.observe_pcm(1250, 0, 1600)
            ep.observe_pcm(1490, 320*4000**2, 320)
            msg = dict(text=joined, stability=.01)
            ep.transcript(msg, heard)
            lead.observe(msg, heard)
            ep.observe_pcm(1600, 480*4000**2, 480)
            ep.observe_pcm(1800, 0, 1600)
            self.assertFalse(ep.pause.active)
            self.assertTrue(ep.resumed_request)
            for pos in (1799,1800):
                lead.offer(pos, pos-1600, False, None, lambda *_: asyncio.sleep(0),
                           pause=ep.pause, continuation=ep.resumed_request)
                self.assertEqual(bool(lead.binding), allowed and pos == 1800)
            ep.activity(dict(type='SPEECH_ACTIVITY_END',offset_ms=1850))
            self.assertEqual(ep.end_reason(2450), 'speech_activity_end' if allowed else None)
            ep.observe_pcm(2470, 320*4000**2, 320)
            lead.checkpoint(ep.pause, 2470, lambda *_:None)
            self.assertFalse(ep.resumed_request)
            self.assertIsNone(lead.binding)

    async def test_interrupted_draft_never_restarts_on_an_old_transcript(self):
        lead = VoiceLead(lambda _: (), adaptive=True)
        self.addAsyncCleanup(lead.close)
        pause = PhrasePause(120)
        text = FIRST + ' やっぱり、今日はここまでにしよう。'
        def offer(now):
            lead.checkpoint(pause, now, lambda *_: None)
            lead.offer(now, now-pause.voice[-1][0], False, None, lambda *_:asyncio.sleep(0),
                       pause=pause, continuation=True)
        pause.feed(1600,True,100)
        lead.observe(dict(text=text,stability=.01),1600)
        offer(1600)
        self.assertIsNone(lead.binding)
        pause.feed(1720,False,10)
        offer(1720)
        self.assertEqual(lead.binding[0],text)
        self.assertTrue(lead.metrics['continuation_draft'])
        pause.feed(1850,True,100)
        offer(1850)
        self.assertIsNone(lead.binding)
        pause.feed(2010,False,10)
        offer(2010)
        self.assertEqual(lead.attempts,1)
        self.assertIsNone(lead.take(text,None))
        lead.observe(dict(text=text,stability=.01),2020)
        offer(2020)
        self.assertEqual(lead.attempts,2)
        self.assertIsNone(lead.take(text+'いや、続けて。',None))
        self.assertEqual(lead.metrics['draft_result'],'transcript_changed')

    def test_impulse_then_quiet_and_preroll(self):
        self.enterContext(patch('ravora.voice_activity.speech_model',return_value=None))
        watch = ReplyMonitor(-38)
        watch.feed(VOICE[:640])
        self.assertFalse(watch.clear.is_set())
        watch.feed(QUIET*3)
        self.assertTrue(watch.clear.is_set())
        self.assertFalse(watch.continuation)
        watch.feed(VOICE[:400])
        watch.feed(VOICE[400:])
        self.assertTrue(watch.continuation.endswith(VOICE))
        self.assertEqual(len(watch.continuation),32*380)

    def test_fan_and_line_hum_do_not_cancel_a_reply(self):
        for disabled in (False,True):
            with self.subTest(fallback=disabled):
                for hz in (60,120,200):
                    watch=ReplyMonitor(-38)
                    if disabled:watch.vad.model=None
                    watch.feed(QUIET*5)
                    watch.feed(array('h',(int(1600*math.sin(2*math.pi*hz*i/16000+.4))
                                         for i in range(16000))).tobytes())
                    self.assertFalse(watch.continuation)
                    self.assertTrue(watch.clear.is_set())

    async def test_only_local_synthesis_can_start_in_a_pause_before_final(self):
        from test_cohost_preview import DelayedFinal, ManualLocal
        from test_host_pipeline import sound
        async def reaction(controller,text):
            return {'reaction':'neutral'},{}
        self.enterContext(patch('ravora.early_reaction.EarlyReactions._classify', reaction))
        self.enterContext(patch('ravora.voice_activity.speech_model',return_value=None))
        cfg=ProviderSettings(api_enabled=True,stt_api_enabled=True,memory_enabled=False,
                            monthly_reply_llm_usd=1,stt_session_requests=1,voice_speculative=True,
                            voice_local_overlap=True,voice_cohost_preview=True,voice_adaptive_preview=True,
                            voice_resume=True)
        for mode in ('manual','auto'):
            for correction in (None,'いや、いったん中止にしよう。'):
                with self.subTest(mode=mode,correction=correction), tempfile.TemporaryDirectory() as root:
                    edge=DelayedFinal(correction)
                    edge.text=ManualLocal.text
                    events,audio=[],[]
                    async def send(m):events.append(m['kind'])
                    async def pcm(token,chunk):audio.append(chunk)
                    s=FastVoiceSession(cfg,MemoryStore(Path(root)/'test.db'),root,edge,send,pcm)
                    uid=uuid.uuid4().hex
                    try:
                        await s.start_audio(uid,'ja-JP',end_mode=mode,duplex=True)
                        for _ in range(88):
                            await s.audio_chunk(uid,sound(100))
                            await asyncio.sleep(.001)
                        await edge.notify(dict(kind='stt_partial',text=edge.text,stability=.92))
                        for _ in range(2):
                            await s.audio_chunk(uid,QUIET)
                            await asyncio.sleep(.003)
                        await asyncio.wait_for(edge.preview.wait(),2)
                        self.assertEqual(s.active_draft.lead.metrics['local_overlap'],'phrase_pause')
                        self.assertFalse(s.audio_end or s.active_draft.confirmed.is_set() or audio)
                        self.assertFalse(set(events)&{'turn','text','character_action'})
                        await s.end_audio(uid)
                        await asyncio.wait_for(edge.ended.wait(),2)
                        self.assertFalse(audio)
                        edge.confirm.set()
                        await asyncio.wait_for(s.task,4)
                        self.assertEqual(s.phase,'generated')
                        self.assertEqual(b''.join(audio),(b'34' if correction else b'12')*2400)
                        self.assertEqual(len(edge.requested),2 if correction else 1)
                    finally:
                        edge.confirm.set()
                        await s.close()


class ContinuationPreview(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, revision):
        from test_cohost_preview import ManualLocal
        previous = '天気が良ければ出かけたいな。' + FIRST
        request = '二つ目からもう一度説明してくれる？'
        stop = 'いや、この話はやめよう。'
        corrected = revision in ('speech', 'final')
        final = request + stop if corrected else request

        class Client(ManualLocal):
            text = previous + ' ' + request

            async def transcribe_frames(self, frames, emit, **kwargs):
                index = len(self.received)
                self.received.append(bytearray())
                self.notify = emit
                if index:
                    self.second.set()
                async for chunk in frames:
                    self.received[index].extend(chunk)
                if not index:
                    return previous, {}
                self.ended.set()
                await self.confirm.wait()
                return final, {}

            async def generate(self, text, **kwargs):
                if text == previous:
                    self.drafted.set()
                    await asyncio.Event().wait()
                async for part in super().generate(text, **kwargs):
                    yield part

            generate.ray_public_output = True

        reactions = []
        async def reaction(controller, text):
            reactions.append((controller.key, controller._phase.get(), text))
            return {'reaction':'neutral'}, {}
        self.enterContext(patch('ravora.early_reaction.EarlyReactions._classify',reaction))
        self.enterContext(patch('ravora.voice_activity.speech_model',return_value=None))
        folder = self.enterContext(tempfile.TemporaryDirectory())
        store = MemoryStore(Path(folder)/'talk.db')
        cfg = apply_preset(ProviderSettings(api_enabled=True, stt_api_enabled=True,
                           memory_enabled=False, monthly_reply_llm_usd=1, stt_session_requests=2), 'responsive')
        client = Client()
        audio, events = [], []
        async def send(event): events.append(event['kind'])
        async def pcm(token, chunk): audio.append(chunk)
        s = FastVoiceSession(cfg,store,folder,client,send,pcm)
        self.addAsyncCleanup(s.close)
        uid = uuid.uuid4().hex
        async def feed(chunk, count):
            for _ in range(count):
                await s.audio_chunk(uid,chunk)
                await asyncio.sleep(0)

        await s.start_audio(uid,'ja-JP',end_mode='auto',duplex=True)
        await feed(VOICE,5)
        await s.finish_capture(uid,'request_silence')
        await asyncio.wait_for(client.drafted.wait(),3)
        old = s.token
        await feed(VOICE,2)
        await asyncio.wait_for(client.second.wait(),3)
        self.assertFalse(s.current(old))
        self.assertEqual(s.prefix,previous)
        self.assertEqual(events.count('resumed'),1)
        events.clear()
        await feed(VOICE,12)
        await client.notify(dict(kind='stt_partial',text=' ',segment_final=True))
        self.assertFalse(s.endpoint.has_text)
        await feed(QUIET,2)
        if revision == 'heard':
            await client.notify(dict(kind='stt_partial',text=request[:6],stability=.01,final_chars=4))
            async with asyncio.timeout(2):
                while not s.early.value:
                    await asyncio.sleep(.005)
        if revision == 'segment':
            await client.notify(dict(kind='stt_partial',text=request[:-6],stability=.01))
            await feed(QUIET,2)
            self.assertFalse(client.requested)
            await client.notify(dict(kind='stt_partial',text=request,segment_final=True,final_chars=len(request)))
        else:
            await client.notify(dict(kind='stt_partial',text=request,stability=.01))
        await feed(QUIET,4)
        await asyncio.wait_for(client.preview.wait(),3)
        first = s.active_draft
        self.assertFalse(first.confirmed.is_set() or s.audio_end or client.ended.is_set())
        self.assertTrue(first.lead.metrics['continuation_draft'])
        self.assertEqual(client.requested,[client.text])
        if revision == 'speech':
            client.preview.clear()
            await feed(VOICE,4)
            self.assertTrue(first.discarded)
            await feed(QUIET,3)
            self.assertEqual(client.requested,[client.text])
            await client.notify(dict(kind='stt_partial',text=request+stop,stability=.01))
            await feed(QUIET,2)
            await asyncio.wait_for(client.preview.wait(),3)
            self.assertIsNot(s.active_draft,first)
        await client.notify(dict(kind='stt_activity',type='SPEECH_ACTIVITY_END',offset_ms=s.audio_size/32))
        for _ in range(7):
            if s.audio_end:break
            await feed(QUIET,1)
        await asyncio.wait_for(client.ended.wait(),3)
        self.assertFalse(audio or set(events)&{'turn','text','character_action'})
        self.assertEqual(len(client.received),2)
        self.assertEqual(len(client.received[1]),s.audio_size)
        if revision == 'context':
            s.prompts = {**s.prompts, 'ja-JP':s.prompts['ja-JP']+'\nゆっくり話す。'}
        await client.notify(dict(kind='stt_partial',text=final,segment_final=True,final_chars=len(final)))
        await asyncio.sleep(0)
        self.assertEqual(s.early.partial_started,revision == 'heard')
        client.confirm.set()
        await asyncio.wait_for(s.task,4)
        self.assertEqual(s.phase,'generated',events)
        self.assertEqual(b''.join(audio),(b'34' if corrected else b'12')*2400)
        again = corrected or revision == 'context'
        self.assertEqual(client.requested,[client.text]+([previous+' '+final] if again else []))
        partial = [('partial',previous+' '+request[:4])] if revision == 'heard' else []
        self.assertEqual([(phase,text) for key,phase,text in reactions if key==s.key],
                         partial+[('final',previous+' '+final)])
        self.assertTrue(s.played(s.token,s.expected_frames))
        self.assertFalse(s.played(old,s.expected_frames))
        history = store.history(s.s.mode+':'+s.viewer,developer_session=s.inbox.session,verbatim=True)
        self.assertEqual(history,[('user',client.requested[-1]),('model',client.spoken[-1])])

    async def test_early_local_pcm_is_private_until_confirmed(self):
        await self.exercise(None)

    async def test_second_correction_replaces_preview_on_the_same_stream(self):
        await self.exercise('speech')

    async def test_negative_final_discards_prepared_audio(self):
        await self.exercise('final')

    async def test_same_text_with_changed_prompt_gets_a_new_reply(self):
        await self.exercise('context')

    async def test_partial_reaction_requires_confirmed_words_from_the_new_speech(self):
        await self.exercise('heard')

    async def test_late_complete_segment_does_not_trigger_two_reaction_passes(self):
        await self.exercise('segment')


class ScriptedClient(MockVoiceClients):
    def __init__(self):
        self.samples = []
        self.final, self.reply = asyncio.Event(), asyncio.Event()
        self.prompts = []
        self.transcripts = [FIRST, REST]

    async def transcribe_frames(self,frames,emit,**kwargs):
        index = len(self.samples)
        self.samples.append(bytearray())
        async for data in frames:
            self.samples[index].extend(data)
            if len(self.samples[index]) == 6400:
                await emit(dict(kind='stt_partial',text=self.transcripts[index] or 'あ',stability=.9))
        if not index:
            await self.final.wait()
        text = self.transcripts[index]
        if not text:
            raise EdgeError('STT_NO_FINAL_TRANSCRIPT')
        await emit(dict(kind='stt_partial',text=text,segment_final=True,final_chars=len(text)))
        return text, {}

    async def generate(self,text,**options):
        self.prompts.append(text)
        if text == FIRST:
            await self.reply.wait()
        async for part in super().generate(text,**options):
            yield part


class ResumeSession(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch('ravora.voice_activity.speech_model',return_value=None))
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = MemoryStore(Path(root.name)/'session.db')
        self.events, self.audio = [], []
        async def send(value):self.events.append(value)
        async def pcm(token,data):self.audio.append((token,data))
        self.client = ScriptedClient()
        settings=apply_preset(ProviderSettings(memory_enabled=False,early_reaction_enabled=False),'responsive')
        self.session = FastVoiceSession(settings,self.store,root.name,self.client,send,pcm,mock=True)
        self.addAsyncCleanup(self.session.close)
        self.uid = uuid.uuid4().hex

    async def wait(self, check):
        async with asyncio.timeout(4):
            while not check():
                await asyncio.sleep(.002)

    async def chunks(self,*blocks):
        for block in blocks:
            await self.session.audio_chunk(self.uid,block)
            await asyncio.sleep(0)

    async def initial(self,duplex=True,mode='auto'):
        await self.session.start_audio(self.uid,'ja-JP',end_mode=mode,duplex=duplex)
        await self.chunks(VOICE,VOICE,VOICE,QUIET)
        await self.session.finish_capture(self.uid, 'request_silence')
        self.assertIsNotNone(self.session.monitor)

    async def finish_rest(self):
        s=self.session
        self.assertNotEqual(s.input_id,self.uid)
        self.assertEqual(s.phase,'listening')
        await self.chunks(VOICE,VOICE,QUIET)
        await s.end_audio(s.input_id)
        await asyncio.wait_for(s.task,4)
        self.assertEqual(s.phase,'generated', self.events[-3:])
        self.assertEqual(self.client.prompts[-1],FIRST+' '+REST)
        self.assertTrue(self.client.samples[1].endswith(VOICE*3+QUIET))
        self.assertTrue(s.played(s.token,s.expected_frames))
        self.assertFalse(s.played(s.token,s.expected_frames))
        self.assertEqual(len([e for e in self.events if e['kind']=='resumed']),1)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM conversation_turns WHERE played=1").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM developer_inputs WHERE input_state='cancelled' AND code='VOICE_RESUMED'").fetchone()[0],1)

    async def test_speech_during_stt_final_keeps_pcm_and_rejects_old_prompt(self):
        await self.initial()
        await self.chunks(QUIET,VOICE)
        self.client.final.set()
        await self.wait(lambda:self.session.recognized)
        await self.chunks(VOICE)
        self.assertFalse(self.client.prompts or self.audio)
        await self.finish_rest()
        self.assertTrue(self.client.samples[1].endswith(VOICE*4+QUIET))

    async def test_slow_first_recognition_cannot_lose_the_start_of_a_long_correction(self):
        await self.initial()
        await self.chunks(*([VOICE]*25))
        self.assertFalse(self.client.prompts or self.audio)
        self.client.final.set()
        await self.wait(lambda:self.session.recognized)
        await self.chunks(VOICE)
        await self.finish_rest()
        self.assertEqual(self.client.samples[1],VOICE*28+QUIET)

    async def test_during_generation_no_old_packet_and_full_context(self):
        self.client.final.set()
        await self.initial(mode='handsfree')
        await self.wait(lambda:self.client.prompts)
        old=self.session.token
        await self.chunks(VOICE)
        self.client.reply.set()
        await self.finish_rest()
        self.assertNotIn(old,[token for token,_ in self.audio])

    async def test_offline_trial_waits_for_the_rest_of_a_short_correction(self):
        self.session.mic_trial = True
        self.client.final.set()
        await self.initial()
        self.assertEqual(self.session.endpoint.silence_ms,800)
        await self.wait(lambda:self.client.prompts)
        await self.chunks(VOICE)
        endpoint = self.session.endpoint
        self.assertFalse(endpoint.has_text)
        endpoint.activity(dict(offset_ms=100,type='SPEECH_ACTIVITY_END'))
        self.assertIsNone(endpoint.end_reason(1300))
        self.assertEqual(endpoint.end_reason(1600),'speech_activity_end')
        self.client.reply.set()
        await self.finish_rest()

    async def test_after_generation_expire_ack_and_reject_old_pcm(self):
        self.client.final.set()
        self.client.reply.set()
        await self.initial()
        s=self.session
        await asyncio.wait_for(s.task,4)
        old,frames=s.token,s.expected_frames
        self.assertGreater(frames,0)
        await self.chunks(VOICE)
        self.assertEqual(s.endpoint.silence_ms,800)
        self.assertFalse(s.played(old,frames))
        await self.finish_rest()
        self.assertFalse(s.played(old,frames))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT status,played FROM conversation_turns WHERE turn_id=?",(old['turn_id'],)).fetchone(),('cancelled',0))
            self.assertEqual(db.execute("SELECT status FROM utterances WHERE turn_id=?",(old['turn_id'],)).fetchone(),('cancelled',))

    async def test_unknown_correction_does_not_revive_old_turn(self):
        self.client.transcripts[1]=''
        self.client.final.set()
        await self.initial()
        await self.wait(lambda:self.client.prompts)
        await self.chunks(VOICE,VOICE,VOICE,QUIET)
        await self.session.end_audio(self.session.input_id)
        await asyncio.wait_for(self.session.task,4)
        self.assertFalse(self.audio)
        self.assertEqual(self.session.phase,'failed')
        self.assertEqual(self.events[-1]['code'],'STT_NO_FINAL_TRANSCRIPT')

    async def test_unprotected_mic_stops_before_sound(self):
        self.client.final.set()
        self.client.reply.set()
        await self.initial(duplex=False)
        await asyncio.wait_for(self.session.task,4)
        self.assertTrue(self.audio)
        self.assertIsNone(self.session.monitor)
        await self.chunks(VOICE)
        self.assertEqual(self.session.phase,'generated')
        self.assertEqual(len(self.client.samples),1)

    async def test_mute_while_waiting_for_reply(self):
        self.client.final.set()
        await self.initial()
        await self.session.set_mic_muted(True)
        self.assertIsNone(self.session.monitor)
        await self.chunks(VOICE)
        self.client.reply.set()
        await asyncio.wait_for(self.session.task,4)
        self.assertEqual(self.session.phase,'generated')
        self.assertEqual(len(self.client.samples),1)

    async def test_dell_uses_one_capture_and_releases_it(self):
        stream = asyncio.StreamReader()
        opened = []
        closed = asyncio.Event()
        @asynccontextmanager
        async def device(name):
            opened.append(name)
            try:yield stream
            finally:closed.set()
        self.enterContext(patch('ravora.fast_voice.open_microphone',device))
        self.client.final.set()
        s=self.session
        await s.start_audio(self.uid,'ja-JP',dell_device='PCH,0',end_mode='auto',duplex=True)
        stream.feed_data(VOICE*2)
        await self.wait(lambda:s.endpoint.has_text)
        stream.feed_data(VOICE*2+QUIET*12)
        await self.wait(lambda:s.audio_size>=1600*32 or s.audio_end)
        if not s.audio_end:
            stream.feed_data(QUIET*10)
        await self.wait(lambda:self.client.prompts)
        self.assertIsNotNone(s.monitor)
        stream.feed_data(VOICE*4+QUIET*2)
        await self.wait(lambda:s.input_id!=self.uid and s.audio_size>=10000)
        self.assertFalse(closed.is_set())
        await s.end_audio(s.input_id)
        await asyncio.wait_for(s.task,4)
        self.assertEqual(self.client.prompts[-1],FIRST+' '+REST)
        self.assertEqual(opened,['PCH,0'])
        self.assertTrue(closed.is_set())

    async def test_explicit_release_is_final(self):
        await self.session.start_audio(self.uid,'ja-JP',end_mode='manual',duplex=True)
        await self.chunks(VOICE,VOICE,VOICE)
        await self.session.end_audio(self.uid)
        self.assertIsNone(self.session.monitor)
        await self.session.cancel()

    async def test_new_stt_request_must_be_authorized_separately(self):
        self.enterContext(patch('ravora.early_reaction.EarlyReactions._classify',
                                return_value=({'reaction':'neutral'}, {})))
        s=self.session
        s.mock=False
        s.s=replace(s.s,api_enabled=True,stt_api_enabled=True,stt_session_requests=1)
        self.client.final.set()
        await self.initial()
        await self.wait(lambda:self.client.prompts)
        old=s.token
        await self.chunks(VOICE)
        self.assertTrue(s.audio_end)
        self.assertEqual(s.phase,'failed')
        self.assertEqual(self.events[-1]['code'],'STT_SESSION_LIMIT')
        self.assertFalse(s.played(old,1))
        self.assertFalse(self.audio)
        self.assertEqual(len(self.client.samples),1)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT input_state,request_attempted FROM developer_inputs ORDER BY rowid').fetchall(),
                             [('cancelled',1),('held',0)])

    async def test_second_correction_extends_only_the_confirmed_input(self):
        self.client.transcripts.append('夕方の予定だよ。')
        self.client.final.set()
        await self.initial()
        await self.wait(lambda:self.client.prompts)
        await self.chunks(VOICE, VOICE, VOICE, QUIET)
        middle=self.session.input_id
        await self.session.finish_capture(middle,'request_silence')
        await asyncio.wait_for(self.session.task,4)
        stale=self.session.token
        await self.chunks(VOICE,VOICE,VOICE,QUIET)
        self.assertNotIn(self.session.input_id,(middle,self.uid))
        await self.session.end_audio(self.session.input_id)
        await asyncio.wait_for(self.session.task,4)
        self.assertEqual(self.client.prompts[-1],' '.join(self.client.transcripts))
        self.assertFalse(self.session.played(stale,self.session.expected_frames))
        self.assertTrue(self.session.played(self.session.token,self.session.expected_frames))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT played FROM conversation_turns ORDER BY rowid").fetchall(),
                             [(0,),(0,),(1,)])

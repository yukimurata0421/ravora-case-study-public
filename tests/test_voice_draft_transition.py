"""本人用音声の予算予約と確定処理の競合を、外部通信なしで検証する。"""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ravora import developer_reference as refs, voice_trace
from ravora.developer_profile import SessionExcerpts
from ravora.fast_draft import FastDraft
from ravora.host_pipeline import VoiceLead
from ravora.luna_budget import ConsoleLimits
from ravora.luna_transport import CheckedDispatch, PreviewExpired
from ravora.ray_character import CharacterRuntime
from ravora.settings import ProviderSettings


class Transition(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.limits = ConsoleLimits(20000, 20000, 20000)
        self.s = SimpleNamespace(s=ProviderSettings(developer_id='test',memory_enabled=True,
            context_enabled=True), character=CharacterRuntime(), early=SimpleNamespace(value=None),
            store=SimpleNamespace(console_allowance=self.limits), session_memory=True,
            luna=SimpleNamespace(early_dispatch=True,limits=self.limits), token=None,
            input_current=lambda key: key == 'local', luna_continuation=lambda text:'',
            reply_prompt=lambda *a,**kw:'', local_speech=lambda lang:None,recent_questions=[])
        self.text='僕のリポジトリは見えている？'
        self.lead=VoiceLead(lambda _:[])
        self.lead.binding=(self.text,None)
        self.journal=voice_trace.Journal()
        self.enterContext(voice_trace.bind(self.journal.start(1),1))
        self.d=FastDraft(self.s,'local',self.lead)
        self.d.trace_number=1
        self.d.reference_count=0
        self.history=[('user','聞こえる？'),('model','ええ。')]
        self.old=Mock(return_value=True)
        self.new=Mock(return_value=True)
        self.d.recent=self.rows(True)
        self.addAsyncCleanup(self.d.close)
        self.addAsyncCleanup(self.lead.close)

    def rows(self,preview,event='event',text=None):
        item=refs.entry(refs.RECENT_EXCHANGE,refs.exchange_text('聞こえる？','ええ。'))
        return SessionExcerpts([item],text or self.text,self.limits,[(event,item)],
                               self.old if preview else self.new,preview=preview)

    def test_personal_query_uses_verified_excerpts(self):
        self.assertIsNotNone(self.d.plan(self.text,None,self.history))
        self.assertTrue(self.lead.metrics['draft_personal'])
        self.assertIsNone(self.d.options['grounding'])

    async def test_only_reserving_matching_unsent_draft_has_bounded_verification_grace(self):
        lead = self.lead
        lead.draft_through = 900
        with patch.object(lead, 'draft', asyncio.get_running_loop().create_future()):
            waiting = self.d.checking_reference
            self.assertTrue(waiting(self.text, 810, 1459))
            self.assertFalse(waiting(self.text, 810, 1460))
            self.s.luna.dispatch = Mock()
            self.d._reserve_luna('job', 1000, 400, 1)
            self.assertTrue(waiting(self.text, 810, 1579))
            self.assertEqual(lead.metrics['draft_reservation_grace_ms'], 119)
            self.assertFalse(waiting(self.text, 810, 1580))
            self.assertFalse(waiting(self.text + '撤回', 810, 1460))
            self.assertFalse(waiting(self.text, 901, 1460))
            for key, value in [('requests', 1), ('discarded', True), ('finalizing', True),
                               ('recent', None), ('recent', self.rows(True, text='訂正'))]:
                with patch.object(self.d, key, value):
                    self.assertFalse(waiting(self.text, 810, 1460))
            lead.draft.set_result(None)
            self.assertFalse(waiting(self.text, 810, 1460))

    async def test_grace_starts_during_reservation_without_approving_a_send(self):
        from threading import Event
        entered, release = asyncio.Event(), Event()
        loop = asyncio.get_running_loop()
        sent = []
        self.lead.draft_through = 3260
        context = self.d.dispatch_context()
        def reserve(*args):
            loop.call_soon_threadsafe(entered.set)
            self.assertTrue(release.wait(2))
        self.s.luna.dispatch = Mock(side_effect=reserve)
        def verify():
            if not context.current():
                raise PreviewExpired('LUNA_VOICE_INPUT_HELD')
        dispatch = CheckedDispatch(verify, lambda *args: sent.append(args),
                                   lambda *args: self.d._reserve_luna('job', *args))
        task = asyncio.create_task(dispatch.authorize(1000, 400, 1))
        with patch.object(self.lead, 'draft', task):
            try:
                await asyncio.wait_for(entered.wait(), 1)
                self.assertTrue(self.d.checking_reference(self.text, 2970, 3820))
                self.assertFalse(self.d.checking_reference(self.text, 3261, 3820))
                self.assertFalse(self.d.checking_reference(self.text, 2970, 3940))
                self.assertFalse(sent)
                self.old.return_value = False
            finally:
                release.set()
            with self.assertRaises(PreviewExpired):
                await task
        self.assertEqual(self.old.call_count, 2)
        self.s.luna.dispatch.assert_called_once()
        self.assertFalse(sent)

    def test_failed_reservation_releases_grace(self):
        self.s.luna.dispatch = Mock(side_effect=RuntimeError('LIMIT'))
        with self.assertRaisesRegex(RuntimeError, 'LIMIT'):
            self.d._reserve_luna('job', 1000, 400, 1)
        self.assertFalse(self.d.reservation_started.is_set())

    async def test_recheck_full_reply_only_after_final(self):
        from ravora.llm.openai.voice import draft_identity
        import json
        self.d.plan(self.text,None,self.history)
        reply=self.d.speech.reply
        self.d.luna_identity=draft_identity(self.text,reply,'',excerpts=self.d.recent.projection(self.text),
                                             private_voice=True,preference=self.d.recent.preference)
        self.s.luna_sent={self.d.luna_identity}
        self.d.requests=1
        raw=json.dumps(dict(public_output=dict(speech="ここからは見えないわ。",expression="joy",motion="nod"),
                            delivery="plain"), ensure_ascii=False)
        self.d.speech.feed(raw[:1])
        async def finish():
            self.d.speech.feed(raw[1:])
            self.d.speech.finish()
            self.d.valid=True
        self.lead.draft=asyncio.create_task(finish())
        self.lead.resumed()
        self.d.discard()
        self.assertFalse(self.d.pending_for(self.text))
        for ctx in (self.rows(False,event='changed'),self.rows(True),()):
            self.assertIsNone(await self.d.final_pending(self.text,reply,self.d.options,ctx))
        self.assertIsNone(await self.d.final_pending(self.text+'訂正',reply,self.d.options,self.rows(False)))
        self.new.return_value=False
        self.assertIsNone(await self.d.final_pending(self.text,reply,self.d.options,self.rows(False)))
        self.new.return_value=True
        fresh=await self.d.final_pending(self.text,reply,self.d.options,self.rows(False))
        self.assertIsNotNone(fresh)
        self.assertEqual(fresh.speech.final,self.d.speech.final)
        self.assertIsNone(fresh.voice)
        self.assertIsNot(fresh.packets,self.d.packets)
        self.assertTrue(self.d.discarded)
        await fresh.close()

    async def test_style_only_still_requires_current_confirmation(self):
        context=SessionExcerpts([],self.text,self.limits,[],self.new,preview=False,preference='like')
        self.assertFalse(context)
        self.new.return_value=False
        self.assertFalse(await self.d.revalidate(context))
        self.new.assert_called_once()
        self.new.return_value=True
        self.assertTrue(await self.d.revalidate(context))
        self.s.input_current=lambda _:False
        self.assertFalse(await self.d.revalidate(context))

    def test_no_personal_preview_without_valid_evidence(self):
        for rows in (None,self.rows(False),self.rows(True,text='別の質問')):
            self.d.recent=rows
            self.assertIsNone(self.d.plan(self.text,None,self.history))
        self.assertIsNone(self.d.options)
        marks=[r[3:] for r in self.journal.read(0)['events'] if r[2]=='draft_skip']
        self.assertEqual(marks,[(1,8,0,0)])

    async def test_same_utterance_switches_after_reservation_on_worker(self):
        guard=self.d.dispatch_context()
        reserved=asyncio.Event()
        loop=asyncio.get_running_loop()
        sent=[]
        def reserve(n):
            self.d.begin_final(self.text)
            loop.call_soon_threadsafe(reserved.set)
        def verify():
            if not guard.current():
                raise PreviewExpired('LUNA_VOICE_INPUT_HELD')
        task=asyncio.create_task(CheckedDispatch(verify,sent.append,reserve).authorize(1))
        await asyncio.wait_for(reserved.wait(),1)
        self.assertFalse(sent)
        self.d.bind_final(self.rows(False))
        await asyncio.wait_for(task,1)
        self.old.assert_called_once()
        self.new.assert_called_once()
        self.assertEqual(sent,[1])
        self.assertTrue(any(r[2]=='draft_recheck' for r in self.journal.read(0)['events']))

    def test_recheck_separates_waiting_for_final_and_reading_original(self):
        guard=self.d.dispatch_context()
        self.d.begin_final(self.text)
        self.d.bind_final(self.rows(False))
        with patch('ravora.fast_draft.time.monotonic_ns', side_effect=[0,82_125_000,86_125_000]):
            self.assertTrue(guard.current())
        marks=[r[3:] for r in self.journal.read(0)['events'] if r[2]=='draft_recheck']
        self.assertEqual([tuple(row) for row in marks],[(1,1,82.125,4.0)])

    async def test_final_approval_never_substitutes_for_reading_source(self):
        guard=self.d.dispatch_context()
        self.d.begin_final(self.text)
        self.d.bind_final(self.rows(False))
        self.assertTrue(await asyncio.to_thread(guard.current))
        self.new.return_value=False
        self.assertFalse(await asyncio.to_thread(guard.current))
        self.assertEqual(self.new.call_count,2)
        self.old.assert_not_called()

    async def test_other_event_cannot_take_over(self):
        guard=self.d.dispatch_context()
        self.d.begin_final(self.text)
        self.d.bind_final(self.rows(False,'other'))
        self.assertFalse(await asyncio.to_thread(guard.current))
        self.new.assert_not_called()

    async def test_cancellation_releases_the_thread_with_no_approval(self):
        guard=self.d.dispatch_context()
        self.d.begin_final(self.text)
        task=asyncio.create_task(asyncio.to_thread(guard.current))
        await asyncio.sleep(.01)
        self.d.discard()
        self.assertFalse(await asyncio.wait_for(task,.25))
        self.new.assert_not_called()


class Hesitation(unittest.TestCase):
    def test_dont_spend_draft_on_only_thinking(self):
        from ravora.fast_voice import _thinking_only
        for t in ('えっとそうだな。','うーん、そうだなあ。','えーと、', 'あのー'):
            self.assertTrue(_thinking_only(t),t)
        for t in ('えっと、次の話は？','うんそうだね。','あの番組は？','うん？','そうだな。'):
            self.assertFalse(_thinking_only(t),t)


class LeadingSilence(unittest.TestCase):
    def test_leave_a_guard_before_a_single_weak_sample(self):
        from ravora.fast_voice import _leading_quiet_frames
        step=240
        for index in range(20):
            for value in (17,-17):
                buf=bytearray(20*step*2)
                at=2*((index+1)*step-1)
                buf[at:at+2]=value.to_bytes(2,'little',signed=True)
                self.assertEqual(_leading_quiet_frames(buf,48000),step*min(10,max(index-4,0)))

    def test_short_packets_unknown_formats_and_no_signal(self):
        from ravora.fast_voice import _leading_quiet_frames
        for pcm,rate in ((bytes(6721),48000),(bytes(6600),48000),(bytes(9600),24000)):
            self.assertEqual(_leading_quiet_frames(pcm,rate),0)
        self.assertEqual(_leading_quiet_frames(bytes(9600),48000),2400)

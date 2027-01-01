"""本人用の短い区切りと、聞き取りだけに使う方言設定。音声認識器や外部APIは不要。"""
import json
from types import SimpleNamespace
import unittest
from ravora.settings import ProviderSettings

from ravora.fast_draft import FastDraft
from ravora.fast_voice import SpeechEndpoint, _reply_boundary
from ravora.host_pipeline import VoiceLead

QUESTION = 'あしたの予定を教えてくれる？'


def endpoint(**kwargs):
    options = dict(japanese=True, adaptive=True, preview=True, client_vad=True,
                   incremental=True, monitored=True)
    e = SpeechEndpoint(800, **(options | kwargs))
    if e.quiet_speech:
        e.quiet_speech.model = True
        e.quiet_speech.probability = .04
    for t in range(1910, 2010, 10):
        e.observe_pcm(t, 1000 ** 2 * 160, 160)
    e.observe_pcm(2120, 0, 160)
    return e


def snapshot(e, text=QUESTION, covered=2080):
    e.transcript(dict(text=e.prefix+text, snapshot_until_ms=covered), covered)


class MonitoredHandoff(unittest.TestCase):
    def test_draft_without_early_endpoint_does_not_mark_recording_incomplete(self):
        from ravora import voice_trace
        end = endpoint(owner_pause=True)
        snapshot(end, '帰ったら料理をするけども')
        end.owner_delay = None
        end.extended_pause = True
        self.assertTrue(end.private_candidate(2480))
        log = voice_trace.Journal()
        with voice_trace.bind(log.start(2)):
            end.mark_candidate(2480)
        self.assertEqual(log.errors, 0)
        self.assertEqual(log.read(0)['events'][-1][2:], ('turn_candidate', 0, 2080, 0, 480))

    def test_short_opening_preserves_a_draft_for_the_rest_of_the_request(self):
        e = endpoint(owner_pause=True)
        e.last_loud_ms = 480
        snapshot(e, 'それからね。', 560)
        self.assertTrue(e.hold_opening(360))
        self.assertFalse(e.hold_opening(580))
        snapshot(e, '何色かな？', 560)
        self.assertFalse(e.hold_opening(250))
        e.owner_pause = False
        snapshot(e, 'それからね。', 560)
        self.assertFalse(e.hold_opening(360))

    def test_owner_keeps_only_active_preflight_until_sent_or_bounded_timeout(self):
        for sent, changed, wait, expected in ((False,False,540,None),(True,False,540,'monitored_silence'),
                                              (False,True,540,'monitored_silence'),
                                              (False,False,560,'monitored_silence')):
            e = endpoint(owner_pause=True)
            snapshot(e)
            lead = VoiceLead(None, adaptive=True, incremental=True)
            lead.binding, lead.draft_through = (QUESTION + ('訂正' if changed else ''),None), 2120
            lead.draft = SimpleNamespace(done=lambda: False)
            lead.prepare_only = True
            s = SimpleNamespace(s=ProviderSettings(), store=SimpleNamespace(console_allowance=True),
                                input_current=lambda k: True, luna=SimpleNamespace(early_dispatch=True),
                                session_memory=True)
            draft = FastDraft(s, 'active', lead)
            draft.requests = int(sent)
            self.assertEqual(e.end_reason(2120+wait, draft=draft),expected)

    def test_snapshot_needs_actual_coverage_and_the_end_of_the_speech(self):
        e = endpoint()
        snapshot(e)
        self.assertIsNone(e.end_reason(2119))
        self.assertEqual(e.end_reason(2120), 'monitored_silence')
        self.assertEqual(e.diagnostics['monitored_handoff_ms'], 120)
        for age in (1999, 2340):
            e = endpoint()
            snapshot(e, covered=age)
            self.assertIsNone(e.end_reason(2200))
        e = endpoint()
        snapshot(e)
        e.observe_pcm(2160, 1100**2 * 160, 160)
        e.observe_pcm(2300, 0, 160)
        self.assertIsNone(e.end_reason(2560))
        snapshot(e, covered=2340)
        self.assertEqual(e.end_reason(2560), 'monitored_silence')

    def test_elapsed_packet_time_is_not_decoder_progress(self):
        e = endpoint()
        e.decoded_ms = 2080
        e.transcript(dict(text=QUESTION), 2160)
        self.assertIsNone(e.end_reason(2600))
        e.decoded_ms = 2160
        self.assertIsNone(e.end_reason(2600))
        e.decoded_ms = 2240
        self.assertIsNone(e.end_reason(2300))
        self.assertEqual(e.end_reason(2320), 'monitored_silence')

    def test_revised_hypothesis_and_renewed_audio_cannot_reuse_old_word(self):
        e = endpoint()
        e.decoded_ms = 2080
        e.transcript(dict(text=QUESTION), 2160)
        e.decoded_ms = 2240
        e.transcript(dict(text=QUESTION+'でも待って'), 2320)
        e.decoded_ms = 2400
        self.assertIsNone(e.end_reason(2480))
        e = endpoint()
        e.decoded_ms = 1920
        e.transcript(dict(text=QUESTION), 2160)
        e.decoded_ms = 2400
        self.assertIsNone(e.end_reason(2480))

    def test_no_acceleration_without_voice_and_monitor(self):
        for option in ('monitored', 'client_vad', 'incremental', 'japanese', 'preview', 'adaptive'):
            e = endpoint(**{option: False})
            snapshot(e)
            self.assertIsNone(e.end_reason(2250), option)
            self.assertNotIn('monitored_handoff_ms', e.diagnostics)
        for attr, value in [('model', None), ('probability', .22), ('possible_ms', 2090),
                            ('attack_power', 300), ('burst_start', 2050)]:
            e = endpoint()
            snapshot(e)
            setattr(e.quiet_speech, attr, value)
            self.assertIsNone(e.end_reason(2250), attr)
        e = endpoint()
        snapshot(e)
        e.split_here()
        self.assertIsNone(e.end_reason(2370))

    def test_no_preview_or_ordinary_declarative_can_grant_the_floor(self):
        e = endpoint()
        e.transcript(dict(text='予定を教えて', segment_final=True), 2150)
        self.assertIsNone(e.end_reason(2250))
        for text in ('えーっと', '今よかったかな', '待ってください', '話はここまでにしよう',
                     '例文ではどう思う', '先週は何をしたっけ？', '途中だけど', '「教えてくれる？」',
                     'ちょっと待って、それで', '昨日の話はどの辺まで？', '聞いて',
                     '行くことにしたよ', '話は変わるけど、', 'この案にして'):
            self.assertFalse(_reply_boundary(text), text)
        for text in ('夕飯は何だった？', '準備はできますか', '候補を選んでくれますか？',
                     '昨日のニュースを要約してくれるかな', 'この歌詞をどう思う？'):
            self.assertTrue(_reply_boundary(text), text)

    def test_correction_requires_a_complete_new_request(self):
        e = endpoint(prefix=QUESTION)
        snapshot(e, 'やっぱり明日じゃなくて')
        self.assertIsNone(e.end_reason(2370))
        snapshot(e, '前の状態に戻してくれる？')
        self.assertEqual(e.end_reason(2370), 'monitored_silence')
        e.observe_pcm(2400, 1000**2 * 160, 160)
        self.assertFalse(e.resumed_request)

    def test_ready_statement_requires_valid_private_pcm_and_an_identical_fresh_input(self):
        e = endpoint()
        text = '明日の午後からなら行けるよ'
        snapshot(e, text)
        self.assertTrue(e.preview_cue(2120, text))
        self.assertFalse(e.preview_cue(2120, 'さっきの案はやめて'))
        lead = VoiceLead(None, adaptive=True, incremental=True)
        lead.binding, lead.draft_through = (text, None), 2120
        s = SimpleNamespace(s=ProviderSettings(), store=None, input_current=lambda key: key == 'active')
        draft = FastDraft(s, 'active', lead)
        for pcm, valid in ((False, False), (False, True), (True, False)):
            draft.private_pcm, draft.valid = pcm, valid
            self.assertIsNone(e.end_reason(2460, draft=draft))
        draft.valid = True
        lead.draft_through = 1860
        self.assertIsNone(e.end_reason(2460, draft=draft))
        lead.draft_through = 2120
        lead.binding = ('今は行けないよ', None)
        self.assertIsNone(e.end_reason(2460, draft=draft))
        lead.binding = (text, None)
        self.assertEqual(e.end_reason(2460, draft=draft), 'monitored_silence')
        self.assertFalse(draft.confirmed.is_set())
        draft.discard()
        self.assertFalse(draft.prepared_for(text, 2000))


class OwnerAutoEndpoint(unittest.TestCase):
    def test_brief_fragment_can_look_up_before_committing_the_draft_budget(self):
        e = endpoint(monitored=False, owner_pause=True)
        e.last_loud_ms = 1100
        snapshot(e, '青い絵の具。', covered=1200)
        self.assertTrue(e.owner_proposal(1340))
        self.assertEqual(e.draft_floor_ms(), 300)
        self.assertFalse(e.draft_only(1399))
        self.assertTrue(e.draft_only(1400))
        self.assertIsNone(e.end_reason(1400))
        snapshot(e, '青い絵の具？', covered=1240)
        self.assertEqual(e.draft_floor_ms(), 60)
        snapshot(e, '数を教えて。', covered=1240)
        self.assertEqual(e.draft_floor_ms(), 60)
        e = endpoint(monitored=False, owner_pause=True)
        snapshot(e, '青い絵の具。')
        self.assertEqual(e.draft_floor_ms(), 60)

    def test_preparation_does_not_open_the_endpoint_and_needs_current_audio(self):
        for monitored in (False, True):
            e = endpoint(owner_pause=True, monitored=monitored)
            snapshot(e, '本を読むとき。')
            self.assertFalse(e.draft_only(2239))
            self.assertTrue(e.draft_only(2240))
            self.assertFalse(e.owner_proposal(2400))
            self.assertIsNone(e.end_reason(2700))
            e.observe_pcm(2710, 160*1500**2, 160)
            self.assertFalse(e.draft_only(3200))
        for covered in (1980, 2700):
            e = endpoint(owner_pause=True)
            snapshot(e, '本を読むとき。', covered=covered)
            self.assertFalse(e.draft_only(2500))
        for opts in ({'owner_pause': False}, {'owner_pause': True, 'incremental': False}):
            e = endpoint(**opts)
            snapshot(e)
            self.assertFalse(e.draft_only(2600))

    def test_retry_uses_observed_break_without_relaxing_endpoint_or_request_limit(self):
        e = endpoint(owner_pause=True)
        snapshot(e, 'これが箱の奥にあるから。')
        self.assertFalse(e.draft_only(2440))
        self.assertTrue(e.draft_only(2680))
        self.assertIsNone(e.end_reason(2700))
        e.longest_break_ms = 510
        snapshot(e, '大きい時計だよ。')
        self.assertTrue(e.draft_only(2400))
        self.assertFalse(e.draft_only(2589, retry=True))
        self.assertTrue(e.draft_only(2590, retry=True))
        snapshot(e, '時計の針をなんて言うんだろうな。')
        self.assertFalse(e.draft_only(2980, retry=True))
        self.assertTrue(e.draft_only(3100, retry=True))
        self.assertIsNone(e.end_reason(3100))
        e.observe_pcm(3110, 160*1500**2, 160)
        self.assertFalse(e.draft_only(4300, retry=True))

    def test_private_preparation_new_question_needs_both_halves(self):
        e = endpoint(owner_pause=True,prefix='前の話なんだけど。')
        snapshot(e,'街に海ってあったっけ？')
        self.assertTrue(e.draft_only(2450))
        self.assertIsNone(e.end_reason(2600))
        e.interim = e.interim.removeprefix(e.prefix)
        self.assertFalse(e.draft_only(2450))
        for more, accepted in [('紫色のバッグの話。', True), ('「少し待って。」', False),
                               ('最後の説明をしているとき。', False),('それとも。', False)]:
            e = endpoint(owner_pause=True,prefix='帽子の話だと思う。')
            snapshot(e,more)
            self.assertEqual(e.draft_only(2450), accepted, more)
            self.assertIsNone(e.end_reason(2800))

    def test_conditional_setup_keeps_listening_across_inferred_periods(self):
        for phrase in ('本を読むとき。', '変更があった時。', '通知が届かない場合。', '日にちを選べるとしたら'):
            with self.subTest(phrase=phrase):
                e = endpoint(owner_pause=True)
                snapshot(e, phrase)
                self.assertFalse(e.owner_proposal(2700))
                self.assertIsNone(e.end_reason(3000))
                self.assertTrue(e.end_reason(3600))

    def test_breath_length_delays_release_but_accepts_new_conditions_before_playout(self):
        for monitored in (False, True):
            with self.subTest(monitored=monitored):
                e = endpoint(owner_pause=True, monitored=monitored)
                snapshot(e, '旅に出るとき。')
                for t in range(2130, 2660, 10):
                    e.observe_pcm(t, 0, 160)
                for t in range(2660, 3301, 10):
                    e.observe_pcm(t, 160*1100**2, 160)
                e.observe_pcm(3420, 0, 160)
                snapshot(e, '旅に出るとき、どっちがいい？', 3420)
                self.assertTrue(500 <= e.longest_break_ms <= 700)
                self.assertTrue(e.owner_proposal(3700))
                self.assertIsNone(e.end_reason(3700))
                e.observe_pcm(3730, 160*1300**2, 160)
                self.assertFalse(e.owner_proposal(4100))
                self.assertIsNone(e.end_reason(4100))
                e.observe_pcm(4200, 0, 160)
                snapshot(e, '旅に出るとき、どっちがいい？理由も教えて。', 4210)
                self.assertTrue(e.end_reason(4440))

    def test_earlier_breath_does_not_delay_a_whole_new_clause(self):
        e = endpoint(owner_pause=True)
        for t in range(2130, 2660, 10):
            e.observe_pcm(t, 0, 160)
        for t in range(2660, 4660, 10):
            e.observe_pcm(t, 160*1150**2, 160)
        e.observe_pcm(4780, 0, 160)
        snapshot(e, '来週の旅行の前に、手配するものを一つ教えて。', 4780)
        self.assertEqual(e.longest_break_ms, 650)
        self.assertEqual(e.owner_floor_ms, 0)
        self.assertEqual(e.end_reason(4950), 'monitored_silence')

    def test_complete_question_after_a_pause_cue_can_still_use_normal_request_detection(self):
        e = endpoint(owner_pause=True)
        snapshot(e, '一度止めて。明日？')
        self.assertGreaterEqual(e.owner_floor_ms, 1600)
        self.assertIsNone(e.end_reason(3200))
        snapshot(e, 'ちょっと待って夕食の話をしてるの？')
        self.assertFalse(e.owner_proposal(2700))
        self.assertEqual(e.end_reason(2900), 'request_silence')

    def test_declarative_pause_can_prepare_but_not_release_before_correction(self):
        for monitored in (False, True):
            e = endpoint(owner_pause=True, monitored=monitored)
            snapshot(e, '次の休みには一人で遊びに行くつもり。')
            self.assertTrue(e.owner_proposal(2400))
            for delay in (700, 840, 980, 1099):
                self.assertIsNone(e.end_reason(2000+delay))
            e.observe_pcm(3100, 160*1300**2, 160)
            self.assertFalse(e.owner_proposal(3400))
            self.assertIsNone(e.end_reason(3400))

    def test_parenthetical_fragment_retains_floor_and_expires_on_an_actual_question(self):
        for length, floor in ((2000,1600), (12000,3000)):
            e = endpoint(owner_pause=True)
            for tick in range(2130, length+1, 10):
                e.observe_pcm(tick, 160*1200**2, 160)
            if length > 2000:
                e.observe_pcm(length+120, 0, 160)
            snapshot(e, 'もう一回止めてみた。うん、そう。', length+100)
            self.assertFalse(e.owner_proposal(length+400))
            self.assertIsNone(e.end_reason(length+floor-1))
            self.assertEqual(e.owner_floor_ms, floor)
            snapshot(e, 'もう一回止めてみた。うん、そう。場所を教えてくれる？', length+200)
            self.assertEqual(e.owner_floor_ms, 0)
            self.assertTrue(e.end_reason(length+410))

    def test_open_requests_are_not_closed_early_by_the_other_endpoint_paths(self):
        for phrase in ('明日？', '海は？', '紹介する順番は、まず速度の話を先にして'):
            with self.subTest(phrase=phrase):
                e = endpoint(owner_pause=True)
                snapshot(e, phrase)
                self.assertFalse(e.owner_proposal(2700))
                self.assertIsNone(e.end_reason(3200))
                self.assertIsNone(e.end_reason(3599))
                self.assertTrue(e.end_reason(3600))
                # 同じ音声に対して認識が更新されたら、以前の保留判定は残さない。
                snapshot(e, '明日の予定を教えてくれる？', 2180)
                self.assertTrue(e.owner_proposal(2300))
                self.assertEqual(e.end_reason(2400), 'monitored_silence')

    def test_resumed_question_uses_audio_after_restart_but_never_starts_a_draft(self):
        for phrase in ('この町に港ってあったっけ？','待って、今何を確認したの？私まだ見てないんだよね。'):
            with self.subTest(phrase=phrase):
                e=endpoint(owner_pause=True, prefix='前の話なんだけど。')
                snapshot(e,phrase)
                self.assertTrue(e.extended_pause)
                for delay in (500,700,900,1200,1590):
                    self.assertFalse(e.owner_proposal(2000+delay))
                    self.assertIsNone(e.end_reason(2000+delay))
                self.assertEqual(e.end_reason(3600),'owner_silence')
                e.observe_pcm(3610,160*1300**2,160)
                self.assertFalse(e._snapshot_ready(5250))

    def test_new_question_must_stand_on_its_own_after_a_cancel(self):
        for phrase in ('前の話なんだけど。','少し待って。','夏はどうだった？それから、',
                       '街に海ってあったっけ？待って。','「これは何ですか？」','えっと、それとも？',
                       'いくつ選ぶ？三つじゃなくて。','どうすればいい？まだ続きがある。'):
            e=endpoint(owner_pause=True,prefix='何を伝えたっけ？')
            snapshot(e,phrase)
            self.assertFalse(e.extended_pause,phrase)
        e=endpoint(owner_pause=True,prefix='話の続きです。')
        e.transcript({'text':'含まれていない質問だったっけ？','snapshot_until_ms':2080},2080)
        self.assertFalse(e.extended_pause)
        for kwargs in ({'owner_pause':False}, {'owner_pause':True,'incremental':False}):
            e=endpoint(prefix='話の続きです。',**kwargs)
            snapshot(e,'街に海ってあったっけ？')
            self.assertFalse(e.extended_pause)

    def test_continuous_explanation_is_protected_even_without_an_earlier_pause(self):
        # 長い文の途中で質問以外の言い切りがある。過去の長い息継ぎに依存しない。
        for duration, expected in ((14990, 900), (15000, None), (21000, None)):
            with self.subTest(duration=duration):
                e = endpoint(monitored=True, owner_pause=True)
                for at in range(2010, duration+1, 10):
                    e.observe_pcm(at,160*1000**2,160)
                e.observe_pcm(duration+120,0,160)
                snapshot(e, 'ここまでは昨日と同じなんだよね。', duration+120)
                self.assertEqual(e.longest_break_ms,0)
                self.assertEqual(e.owner_delay, expected)
                if expected is None:
                    self.assertFalse(e.owner_proposal(duration+900))
                    self.assertIsNone(e.end_reason(duration+1000))
                else:
                    self.assertEqual(e.end_reason(duration+900), 'owner_silence')

    def test_brief_opening_sound_cannot_trigger_the_new_proposal(self):
        e = SpeechEndpoint(800, japanese=True, adaptive=True, preview=True,
                           client_vad=True, incremental=True, monitored=True, owner_pause=True)
        e.quiet_speech.model = True
        e.quiet_speech.probability = .04
        for at in range(10, 130, 10):
            e.observe_pcm(at,160*1000**2,160)
        e.observe_pcm(240,0,160)
        snapshot(e, 'そっか。', 200)
        self.assertIsNone(e.owner_delay)
        self.assertFalse(e.owner_proposal(900))
        self.assertIsNone(e.end_reason(900))

    def test_deliberate_speaker_keeps_the_floor_during_a_monologue(self):
        e = endpoint(monitored=False, owner_pause=True)
        # 一度650msの息継ぎをして話し続けた。次の区切りは同じ人の発話の中で決める。
        for at in range(2660, 2770, 10):
            e.observe_pcm(at,160*1200**2,160)
        e.observe_pcm(2880,0,160)
        snapshot(e,'それでようやく動いた。',2840)
        self.assertEqual(e.longest_break_ms,650)
        self.assertIsNone(e.end_reason(3460))
        self.assertEqual(e.end_reason(3610),'owner_silence')
        for at in range(15000, 15110, 10):
            e.observe_pcm(at,160*1200**2,160)
        e.observe_pcm(15220,0,160)
        snapshot(e,'途中の間をどうするかで、数字は確かに変わるよね。',15180)
        self.assertIsNone(e.end_reason(17800))
        self.assertFalse(e.owner_proposal(17800))
        snapshot(e,'途中の間をどうするかで、数字は確かに変わるよね。君の意見を教えてくれる？',15200)
        self.assertTrue(e.owner_proposal(15500))
        self.assertIsNone(e.end_reason(15500))
        self.assertEqual(e.end_reason(15800),'owner_silence')

    def test_local_power_can_prepare_but_not_close_during_vad_decay(self):
        e = endpoint(monitored=False, owner_pause=True)
        snapshot(e, '最近は寒くなってきたね。')
        e.quiet_speech.probability = .87
        e.quiet_speech.power.extend([20**2] * 12)
        self.assertFalse(e.owner_proposal(2140))
        self.assertTrue(e.owner_proposal(2160))
        self.assertFalse(e.owner_candidate(2700))
        self.assertIsNone(e.end_reason(2700))
        e.quiet_speech.power.append(200**2)
        self.assertFalse(e.owner_proposal(2710))
        e.quiet_speech.power.extend([10**2] * 12)
        e.quiet_speech.possible_ms = 2810
        self.assertFalse(e.owner_proposal(2940))
        e.observe_pcm(2950, 160*1100**2, 160)
        self.assertFalse(e.owner_proposal(3300))
        self.assertIsNone(e.end_reason(3300))

    def test_isolated_last_sound_can_only_prime_a_guarded_draft(self):
        e = endpoint(monitored=False, owner_pause=True)
        snapshot(e, '綴りを読むね。A-B-C-D。')
        e.pause.active = False
        e.pause.before_burst = None
        self.assertFalse(e.draft_only(2439))
        self.assertTrue(e.draft_only(2440))
        self.assertFalse(e.owner_proposal(2440))
        self.assertFalse(e.owner_candidate(2440))
        self.assertIsNone(e.end_reason(3590))
        self.assertEqual(e.end_reason(3600), 'owner_silence')
        for covered in (1970, 2080):
            e = endpoint(monitored=False, owner_pause=True)
            snapshot(e, '確認です。H-L-N-M。', covered=covered)
            e.pause.active = False
            e.pause.before_burst = None
            self.assertEqual(e.draft_only(2650), covered == 2080)
            e.observe_pcm(2660, 160*1100**2, 160)
            self.assertFalse(e.draft_only(3420))
            self.assertIsNone(e.end_reason(3420))

    def test_spelling_guard_does_not_promise_early_delivery(self):
        for phrase in ('綴りを読むね。A-B-C-D-E-F。', '記号を教えるね。Ａ－Ｂ－Ｃ'):
            e = endpoint(monitored=False, owner_pause=True)
            snapshot(e, phrase)
            self.assertFalse(e.owner_proposal(2900))
            self.assertIsNone(e.end_reason(3590))
            self.assertEqual(e.end_reason(3600), 'owner_silence')
        for phrase in ('分かった。', 'それとも', 'えーっと', 'ちょっと待って。', '英語でA。'):
            e = endpoint(monitored=False, owner_pause=True)
            snapshot(e, phrase)
            if phrase == '分かった。':
                self.assertEqual(e.end_reason(2700), 'owner_silence')
            else:
                self.assertFalse(e.owner_proposal(3020))
                self.assertFalse(e.extended_pause)

    def test_spelling_break_and_revision(self):
        for gap in (500, 700, 900, 1200, 1600, 3500):
            for phrase in ('必要なのは卵と', '「帰って」', 'ちょっと待って。', '呼び方は英語で。A-B-C'):
                e = endpoint(monitored=False, owner_pause=True)
                snapshot(e, phrase)
                self.assertFalse(e.owner_proposal(2000+gap))
                result = e.end_reason(2000+gap)
                if gap < 1600:
                    self.assertIsNone(result)
                if not result:
                    e.observe_pcm(2010+gap, 160*1200**2, 160)
                    self.assertIsNone(e.end_reason(2020+gap))
                    self.assertFalse(e.owner_proposal(2100+gap))

    def test_arm_stats_do_not_keep_waiting_audio_in_the_timeline(self):
        import struct
        from ravora.fast_voice import SpeechOnset
        from ravora.voice_trace import Journal
        events=Journal()
        turn=events.start(2)
        onset=SpeechOnset(-38)
        self.assertIsNone(onset.feed(bytes(640)*12+struct.pack('<h',1000)*960))
        onset.observe(turn)
        rows=events.read(0)['events']
        self.assertEqual([r[2] for r in rows],['open','onset','onset_limit'])
        self.assertEqual(rows[1][4:],(300,-30.3,60))
        self.assertEqual(rows[2][4:],(-38,80,0))

    def test_request_cues_track_full_recognition_revision_and_expire(self):
        from ravora.voice_clauses import request_focus, update_focus
        from ravora.llm.openai.voice import build
        base='最初は花を五本選んで、名前だけを先に聞かせてほしい。'
        corrected=base+'いや、三本で、色が同じ場合だけ先に理由を話してほしい。'
        options=dict(host=True,acting=True,classify=True,focus=True)
        with request_focus(True):
            self.assertIn('五本',update_focus(base+'これでいいかな。')['個数の指定'])
            hints=update_focus(corrected)
            self.assertEqual(hints['個数の指定'],['三本'])
            self.assertIn('先に理由',hints['言い直した箇所'])
            request=json.loads(build(corrected,'ja-JP',**options))
            self.assertNotIn('五本',str(request['input'][0]))
            self.assertIn('三本',str(request['input'][1]))
            self.assertFalse(update_focus(corrected+'この話はやめよう。'))
            self.assertFalse(update_focus('「'+corrected+'」は例文だよ。'))
            self.assertEqual(update_focus(corrected),hints)
        self.assertFalse(update_focus(corrected))
        self.assertNotIn('今回の発話からの抜粋',build(corrected,'ja-JP',**options).decode())

    def test_multiple_axes_order_and_exception_at_the_end(self):
        from ravora.voice_clauses import request_focus, update_focus
        text = ('この間考えた旅行先を、行きたい順と友達に勧めたい順に分けて考えて。'
                '条件は自分で決めてね。それぞれ三つずつ先に選んで、理由は後から聞くよ。'
                'ただ、両方の候補が重なった場合だけ先に理由を教えて。')
        with request_focus(True):
            cues = update_focus(text)
            self.assertEqual(cues['個数の指定'], ['三つ'])
            limits = ''.join(cues['順序・範囲の指定'])
            for term in ('行きたい順','勧めたい順','後から','重なった場合だけ'):
                self.assertIn(term,limits)
            self.assertNotIn('三つ', str(update_focus(text+'訂正、二つでいいよ。')))

    def test_breaks_and_restarts_at_different_offsets(self):
        for gap in (500,700,900,1200,1600,3500):
            e=endpoint(monitored=False,owner_pause=True)
            snapshot(e,'何か考えたんだけど、えっと')
            # PCMを追加する前の通常の猶予内では、継続を示す音声を閉じない。
            if gap<1600:
                self.assertIsNone(e.end_reason(2000+gap))
            else:
                self.assertNotEqual(e.end_reason(2000+gap),'owner_silence')
            e.observe_pcm(2000+gap,160*1200**2,160)
            self.assertFalse(e.owner_candidate(2200+gap))

    def test_private_snapshot_can_start_before_stop(self):
        for phrase, wait in [('次回の日程を教えてくれる？',360), ('聞こえる？',420),
                             ('今日は何かあった?',420), ('どういう意味？',420), ('他の案もある？',420),
                             ('もう少し説明して。',700), ('朝から温かいね。',700), ('よく分からない。',700),
                             ('先週、庭に苗を植えた。',700), ('メモリは余裕があるよね。',900)]:
            with self.subTest(phrase=phrase):
                e=endpoint(monitored=False,owner_pause=True)
                snapshot(e,phrase)
                self.assertTrue(e.owner_candidate(2120))
                self.assertIsNone(e.end_reason(2000+wait-1))
                self.assertEqual(e.end_reason(2000+wait), 'owner_silence')
                self.assertEqual(e.diagnostics['monitored_handoff_ms'], wait)

    def test_short_label_does_not_close_when_the_draft_is_dispatched_early(self):
        def brief(phrase):
            e = SpeechEndpoint(800, japanese=True, adaptive=True, preview=True, client_vad=True,
                               incremental=True, monitored=True, owner_pause=True)
            e.quiet_speech.model = True
            e.quiet_speech.probability = .04
            for tick in range(760, 941, 20):
                e.observe_pcm(tick, 320 * 1200**2, 320)
            e.observe_pcm(1060, 0, 320)
            snapshot(e, phrase, 1060)
            return e

        for phrase in ('ハッシュ名?', 'アルバム名？', 'ＧＰＵ名？'):
            with self.subTest(phrase=phrase):
                e = brief(phrase)
                self.assertTrue(e.private_candidate(1180))
                self.assertIsNone(e.end_reason(1560))
                self.assertIsNone(e.end_reason(1740))
                e.observe_pcm(1740, 320 * 1200**2, 320)
                self.assertIsNone(e.end_reason(1840))
                self.assertFalse(e.owner_candidate(1860))
                e.observe_pcm(1980, 0, 320)
                snapshot(e, '次の予定を教えてくれる？', 1980)
                self.assertEqual(e.owner_floor_ms, 0)
                self.assertEqual(e.end_reason(2200), 'monitored_silence')

        e = brief('アルバム名？')
        self.assertIsNone(e.end_reason(1839))
        self.assertEqual(e.end_reason(1840), 'owner_silence')
        self.assertEqual(brief('聞こえる？').end_reason(1360), 'owner_silence')
        self.assertEqual(brief('どういう意味？').end_reason(1360), 'owner_silence')
        longer = endpoint(owner_pause=True)
        snapshot(longer, 'アルバム名？')
        self.assertEqual(longer.end_reason(2420), 'owner_silence')

    def test_wait_for_an_open_ended_or_quoted_request(self):
        for t in ['ひとつ目は？','どの辺まで？','例えば聞こえる？','「元気なの？」','あれ、なんだったっけ？',
                  '待って、何かあった？','もっと話してもいいかな？','早く着いたらそこから。',
                  '続きはえっと。','帰ってから、','目当ての色は違うんだけど。','台詞はこれでいいの？',
                  '本当はこれじゃなくて。','うん。','いまは訂正してほしい。','僕が行くか、それとも？',
                  'とりあえずなんでも？','何かあったかも！','自分でも驚いたけども。',
                  '記号を伝えるから。A-B-C。','新しい名前は、ええと、Ｘ－２','読み方はアイ、エヌ。',
                  '順に挙げるから。アルファ。','えっと、次は','三つ目は','そっちじゃなくて、']:
            with self.subTest(phrase=t):
                e=endpoint(monitored=False,owner_pause=True)
                snapshot(e,t)
                self.assertFalse(e.owner_candidate(2800))
                self.assertIsNone(e.end_reason(2800))

    def test_vad_and_snapshot_are_both_required(self):
        for kw in ({'owner_pause':False},{'japanese':False},{'incremental':False},{'prefix':'さっきの話'}):
            e=endpoint(**({'monitored':False,'owner_pause':True}|kw))
            snapshot(e,'話は聞こえる？')
            self.assertFalse(e.owner_candidate(2600))
            self.assertIsNone(e.end_reason(2600))
        for what in ('no_vad','voice','stale','future','burst','split','segment','no_snapshot'):
            e=endpoint(monitored=False,owner_pause=True)
            snapshot(e,'話は聞こえる？')
            if what=='no_vad':e.quiet_speech.model=None
            if what=='voice':e.quiet_speech.probability=.2
            if what=='stale':e.snapshot_ms=1990
            if what=='future':e.snapshot_ms=2601
            if what=='burst':e.quiet_speech.possible_ms=2350
            if what=='split':e.split_here()
            if what=='segment':e.segment_final=True
            if what=='no_snapshot':e.transcript(dict(text='話は聞こえる？'),2080)
            self.assertFalse(e.owner_candidate(2600),what)
            self.assertIsNone(e.end_reason(2600),what)

    def test_voice_after_command_restarts_wait_and_requires_new_snapshot(self):
        e=endpoint(monitored=False,owner_pause=True)
        snapshot(e,'もう一度説明して。')
        self.assertIsNone(e.end_reason(2590))
        e.observe_pcm(2600,160*1300**2,160)
        e.observe_pcm(2960,0,160)
        self.assertIsNone(e.end_reason(3320))
        snapshot(e,'もう一度説明して。赤いほうなの？',2680)
        self.assertIsNone(e.end_reason(3019))
        self.assertEqual(e.end_reason(3020),'owner_silence')

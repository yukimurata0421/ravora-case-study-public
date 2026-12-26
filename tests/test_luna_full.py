"""日本語19時枠の通常処理を一時DB・代替接続で通す。実ユーザーの入力は使わない。"""
import importlib.util
import unittest
if not importlib.util.find_spec('av') or not importlib.util.find_spec('numpy') or not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

from dataclasses import replace
from types import SimpleNamespace
import json
import threading
import time
import unittest
from unittest.mock import patch

import test_luna_slot as fixture
from ravora import luna_budget, twitch_moderation, twitch_privacy
from ravora.comments import Comment
from ravora.conversation import _SpeechTurn
from ravora.desk_decision import Cue, Decision, DeskTurn, VERDICTS
from ravora.desk_bank import Lineup
from ravora.desk_topics import CASES, THEMES
from ravora.desk_show import DeskOpening, DeskShow
from ravora.llm import public
from ravora.llm.openai import chat, desk, moderation
from ravora.luna_program import JapaneseProgram
from ravora.reply_extension import ExtensionTurn
from ravora.reply_generation import ReplyGeneration
from ravora.twitch_banter import mode_for
from ravora.twitch_voice import profile_live_turn
# このモジュールは既定の時計を読み込み時に束縛する。各テストの固定時刻より先に読み込む。
from ravora.world_topics import Offer, TopicOpening


def answer(text):
    return dict(public_output=dict(speech=text, expression='joy', motion='nod'))


class Connection(fixture.Replies):
    def __init__(self, key):
        super().__init__(key)
        self.outputs = []

    async def generate(self, wire, profile, usage, reserve):
        if self.before:
            self.before()
        body = json.loads(wire)
        assert body['max_output_tokens'] == profile.output_limit
        assert body['store'] is False and body['model'] == 'gpt-6-luna' and body['service_tier'] == 'fast'
        assert 'previous_response_id' not in body
        reserve(len(wire)+20, profile.output_limit, 1)
        self.requests.append(wire)
        if self.fail:
            raise TimeoutError
        result = self.outputs.pop(0)
        if self.after:
            self.after()
        usage.update(response_model=profile.model, service_tier=profile.tier, input_tokens=200,
                     cached_input_tokens=0, cache_write_tokens=0, cache_write_reported=True, output_tokens=35,
                     total_tokens=235, thought_tokens=0, rpc_attempts=1)
        usage['cost_nanousd'] = profile.price(usage)
        yield json.dumps(result, ensure_ascii=False)


class Complete(unittest.TestCase):
    def setUp(self):
        fixture.JapaneseSlot.setUp(self)
        self.config = replace(self.config, public_interactions=True,
                              allow_live_host_text=getattr(self,'allow_host',False))
        self.program = JapaneseProgram(self.store, self.program.slot, self.config, allow_article_text=True)
        with patch.object(fixture, 'Replies', Connection):
            fixture.JapaneseSlot.build(self)
        self.chat = self.live.sockets['viewer']
        self.desk = self.live.sockets['tier']
        self.review = self.live.sockets['review']
        self.clock.return_value += 5

    def tearDown(self):
        for target in (self.network, self.tls, self.http):
            target.assert_not_called()
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM provider_calls WHERE provider='gemini' AND attempted=1").fetchone(), (0,))

    def post(self, text, *, cue=None, key='turn', owner='112233', name='Guest', extra=False,
             opening=None, host=False):
        initiative = opening is not None or cue and not cue.owner
        if initiative:
            opening = opening or DeskOpening('human_emotions', desk_turn=DeskTurn(cue))
            text = opening.message
            post = Comment('ray-initiative', self.session, key, 'ray', 'Ray', text, time.time())
            row = self.inbox.claim_idle_initiative(post)
        else:
            post = (Comment('live-host',self.session,key,'host','Host',text,time.time()) if host else
                    Comment('twitch', '12345678', key, owner, name, text, time.time()))
            self.assertEqual(self.inbox.put(post), 'queued')
            row = self.inbox.take()
        self.assertIsNotNone(row)
        self.assertTrue(self.inbox.bind(row['receipt'], key, prefetched=not initiative and not host))
        profile_live_turn(self.app, self.pipe.bridge, row, self.app.initiative_language)
        if cue and cue.owner == 'author':
            cue = replace(cue, owner=row['viewer'])
        self.control.desk_turn = DeskTurn(cue) if cue and not initiative else None
        self.control.initiative_audio_limit = 30
        turn = _SpeechTurn(self.control, row['comment'], row['viewer'], key, lambda *_: None,
                           threading.Event(), opening)
        self.assertTrue(turn.begin())
        turn.load_history()
        turn.select_memories()
        turn.extension = ExtensionTurn(lambda: 1) if extra else None
        if extra:
            turn.extension.first_signal()
        turn.original_pieces = []
        turn.viewer_tone = mode_for(text)
        self.lines = []
        turn.put = lambda value: self.lines.append(value.speech) if value else None
        self.receipt = row['receipt']
        return turn

    def run_turn(self, t):
        ReplyGeneration(t).generate()
        self.assertFalse(t.producer_error, t.producer_error)
        self.assertTrue(self.lines)
        self.store.finish(t.turn_id, ''.join(self.lines), 'completed', t.metrics)
        self.inbox.finish(self.receipt, 'completed')

    def calls(self):
        with self.store.connect() as db:
            return db.execute("""SELECT json_extract(summary,'$.purpose'),state,attempted
                FROM provider_calls WHERE provider IN ('gemini','openai') ORDER BY rowid""").fetchall()

    def played_news(self, *, acknowledge=True):
        line = '公園の桜は、週末に見頃を迎えるそうです。'
        stamp = time.time() - 1
        self.store.start('item','cloud:ray','番組',usage_session=self.session)
        self.store.finish('item',line,'completed',dict(conversation_series=dict(article=dict(sentence=1))))
        with self.store.connect() as db:
            db.execute("UPDATE conversation_turns SET played=1 WHERE turn_id='item'")
            db.execute("""INSERT INTO studio_inputs(receipt,session,source,viewer,published,received,
                status,turn_id,first_written,last_written,played_at) VALUES('i',?,'ray-initiative',
                'local',?,?,'played','item',?,?,?)""",(self.session, stamp-3, stamp-3, stamp-2, stamp, stamp))
            db.execute("""INSERT INTO studio_program_units(turn_id,session,phase,opened,completed,clip_samples,topic_key)
                VALUES('item',?,'discussion',?,0,4800,'flower')""",(self.session,stamp-2))
            db.execute("""INSERT INTO utterances(utterance_id,turn_id,chunk_index,text,duration_seconds,
                status,created_at,playback_ack_at) VALUES('clip','item',0,?,1,?,?,?)""",
                (line,'playback_acknowledged' if acknowledge else 'cancelled',stamp-2,stamp if acknowledge else None))
        return line

    def test_public_chat_switch_does_not_authorize_live_host(self):
        t = self.post('空に似合う風船の色は？',host=True)
        self.assertTrue(t.live_host)
        ReplyGeneration(t).generate()
        self.assertFalse(self.calls() or self.lines)

    def test_opening_keeps_history_and_raw_angles_local(self):
        from ravora.ray_character import CharacterOpening
        t = self.post('',opening=CharacterOpening('music',angle='private history',greeting=True))
        program = self.live.sockets['program']
        program.outputs = [answer('こんばんは。今夜も一緒に楽しみましょうね。')]
        self.run_turn(t)
        self.assertEqual(self.calls(),[('initiative','accepted',1)])
        self.assertNotIn('private history',program.requests[0].decode())
        self.assertIn('こんばんは',''.join(self.lines))

    def offer(self,*,approved=True):
        from ravora.world_sources import Fact
        fact = Fact('film/test','Test film','music','','https://example.org/r','film_theme',
                    ('A','B'),composer='Example Composer',written_for_film=True)
        item = Offer('version','world',fact,time.time()+150,1,previous='private history')
        t = self.post('',opening=TopicOpening('music',offer=item))
        self.control.grounding_current = lambda x: x is item
        program = self.live.sockets['program']
        program.outputs = [dict(check='song_origin'),dict(noticed=['映画「Test film」の主題歌に注目したの。'],
                           checked=['映画のための書き下ろしなのね。'],
                           perspective=['私なら、劇伴と歌の境目を聴き比べたいわ。']),dict(approved=approved)]
        return t,program

    def test_public_offer_requires_the_pick_composition_and_review(self):
        turn,program = self.offer()
        self.run_turn(turn)
        self.assertEqual(self.calls(),[(key,'accepted',1) for key in luna_budget.ON_AIR_ACTIONS])
        self.assertTrue(turn.metrics['world_topic_review'])
        self.assertNotIn('private history',b''.join(program.requests).decode())
        self.assertNotIn('song_origin',''.join(self.lines))
        self.assertEqual(len(self.lines),3)

    def test_public_offer_held_on_disagreement_or_expiry(self):
        turn,program = self.offer(approved=False)
        ReplyGeneration(turn).generate()
        self.assertEqual(len(program.requests),3)
        self.assertFalse(self.lines)
        self.assertEqual(turn.metrics['initiative_hold'],'WORLD_TOPIC_THOUGHT_UNVERIFIED')

    def test_topic_expires_as_first_answer_arrives(self):
        turn,program = self.offer()
        program.after = lambda: setattr(self.control,'grounding_current',None)
        ReplyGeneration(turn).generate()
        self.assertEqual(len(program.requests),1)
        self.assertFalse(self.lines)

    def test_editorial_proposal_is_separate_from_played_turn(self):
        from ravora.topic_ending import TopicEnding
        line = self.played_news()
        policy = TopicEnding.for_program(self.live.slot,self.app,self.control.s)
        self.addCleanup(policy.close)
        self.news.answer = lambda wire: dict(choice='end_slot')
        data = dict(language='ja',ray_words=line,follow_up_question='非公開質問',viewer='非公開の名前',
                    unread_articles=0,news_exhausted=True,current_interests={'端末の設定':1})
        self.assertEqual(policy.decide('item',data),'end_slot')
        self.assertFalse(policy.ended)
        self.assertEqual(len(self.news.bodies),1)
        wire = json.dumps(self.news.bodies[0],ensure_ascii=False)
        self.assertIn(line,wire)
        self.assertNotIn('非公開',wire)
        self.assertNotIn('端末の設定',wire)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT status,played FROM conversation_turns WHERE turn_id='item'").fetchone(),
                             ('completed',1))
        self.assertEqual(self.calls(),[('topic_end_decision','accepted',1)])

    def test_editorial_proposal_checks_ack_now_and_before_spend(self):
        from ravora.topic_ending import TopicEnding
        line = self.played_news()
        policy = TopicEnding.for_program(self.live.slot,self.app,self.control.s)
        self.addCleanup(policy.close)
        def cancel():
            with self.store.connect() as db:
                db.execute("UPDATE utterances SET status='cancelled' WHERE turn_id='item'")
        self.news.before = cancel
        for _ in range(2):
            self.assertEqual(policy.decide('item',dict(language='ja',ray_words=line)),'continue')
        self.assertFalse(self.news.bodies or policy.ended)
        self.assertFalse(any(attempt for _,_,attempt in self.calls()))

    def test_reply_with_only_aired_news(self):
        line = self.played_news()
        t = self.post('今の話、桜の見頃はいつかしら？')
        t.history = [('user','private memo Axyz')]
        self.chat.outputs = [answer('公園の桜は週末に見頃を迎えそうね。')]
        self.run_turn(t)
        self.assertEqual(t.metrics['luna_reply']['aired_lines'], 1)
        wire, = self.chat.requests
        self.assertIn(line,wire.decode())
        self.assertNotIn('Axyz',wire.decode())

    def test_no_unplayed_or_mismatched_news(self):
        self.played_news(acknowledge=False)
        with self.store.connect() as db:
            self.assertFalse(public.aired(db,self.session,time.time()))
            db.execute("""UPDATE utterances SET status='playback_acknowledged',playback_ack_at=?,
                        text='読み上げた部分だけ。' WHERE turn_id='item'""",(time.time(),))
            self.assertFalse(public.aired(db,self.session,time.time()))

    def test_expired_or_swapped_session_no_request(self):
        t = self.post('Would a blue kite look good?')
        with self.store.connect() as db:
            db.execute("UPDATE conversation_turns SET usage_session=NULL WHERE turn_id='turn'")
        self.assertIsNone(self.live.viewer(t))
        self.assertFalse(self.chat.requests)

    def automatic(self):
        return self.post('',cue=Cue('tier','マーチ','次はマーチ。',tuple('SABCF'),
            Decision('A',('歩く速さが心地よいね。','拍が聞き取りやすいの。')),
            theme='掃除の音楽',rule='手がリズムに乗るか',ask_listener=False))

    def close_schedule(self):
        with self.store.connect() as db:
            db.execute("UPDATE twitch_schedule_runs SET finished_at=?", (time.time(),))

    def test_stop_between_tier_lead_and_draft_keeps_stock_decision(self):
        t = self.automatic()
        self.desk.before = self.close_schedule
        self.run_turn(t)
        self.assertNotEqual(t.metrics['desk']['source'],'model')
        self.assertFalse(self.desk.requests)
        self.assertEqual(self.calls(),[('desk_tier','cancelled_before_send',0)])

    def test_unbound_tier_cannot_reach_the_review_or_emit_draft(self):
        t = self.automatic()
        self.desk.outputs = [dict(rank='S', peer='', before='短い音には勢いがあるの。',
                                  after='弾む感じがとてもいいわね。', question='')]
        self.desk.after = self.close_schedule
        self.run_turn(t)
        self.assertNotEqual(t.metrics['desk']['source'],'model')
        self.assertNotIn('勢い',''.join(self.lines))
        self.assertEqual(self.calls(),[('desk_tier','accepted',1)])

    def test_local_memory_needs_playback_and_goes_away_on_removal(self):
        from ravora.memory_extraction import BroadcastPreferenceExtractor
        worker = self.control.memory_worker
        self.assertEqual(worker.policy, BroadcastPreferenceExtractor.policy)
        self.assertFalse(worker.remote)
        for text in ('I like coffee. Forget this.', 'I like tea.非公開', 'Do I like jazz?', '私は散歩が好き？'):
            self.assertFalse(worker.extractor.extract(text).preferences)
        self.assertEqual(worker.extractor.extract('私は読書が好き。').preferences[0].topic,'reading')
        t = self.post('I really like coffee.')
        self.store.finish(t.turn_id,'Coffee sounds good.','completed',{})
        with self.store.connect() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM memory_jobs').fetchone())
        self.assertTrue(self.store.played(t.turn_id,scope='cloud',memory_policy=worker.policy))
        worker.wake()
        self.assertTrue(worker.wait_for(t.viewer))
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT topic_key,approval_method FROM memory_items').fetchall(),
                             [('coffee',worker.policy)])
            self.store.remove_source(db,self.receipt,time.time())
            self.assertIsNone(db.execute('SELECT 1 FROM memory_items WHERE deleted_at IS NULL').fetchone())
        self.assertFalse(self.calls())

    def show(self):
        return DeskShow('hybrid',0,7200,clock=lambda: 0,selected=Lineup(THEMES,CASES,()))

    def store_like(self, text, key):
        t = self.post(text,key=key)
        self.store.finish(key,'Thanks for sharing.','completed',{})
        self.inbox.finish(self.receipt,'completed')
        worker = self.control.memory_worker
        self.assertTrue(self.store.played(key,scope='cloud',memory_policy=worker.policy))
        worker.wake()
        self.assertTrue(worker.wait_for(t.viewer))
        self.clock.return_value += 8
        return self.receipt

    def test_own_explicit_recall_stays_local_in_both_languages(self):
        receipt = self.store_like('I really like coffee.','note')
        q = self.post('私の好きな飲み物覚えてる？',key='recall')
        self.run_turn(q)
        self.assertIn('コーヒー', self.lines[0])
        self.assertEqual(q.metrics['tts_route']['decision'],'local_only')
        self.clock.return_value += 8
        other = self.post('What is my favorite drink?',key='other',owner='778899')
        self.run_turn(other)
        self.assertNotIn('coffee', self.lines[0].lower())
        with self.store.connect() as db:
            self.store.remove_source(db,receipt,time.time())
        self.clock.return_value += 8
        deleted = self.post('What is my favorite drink?',key='deleted')
        self.run_turn(deleted)
        self.assertNotIn('coffee', self.lines[0].lower())
        self.assertFalse(self.calls())

    def test_no_guess_from_several_confirmed_drinks(self):
        self.store_like('I love tea.','note-one')
        self.store_like('私はコーヒーが好き。','note-two')
        q = self.post('What is my favorite drink?',key='recall')
        self.run_turn(q)
        self.assertNotRegex(self.lines[0].lower(),'coffee|tea')
        self.assertFalse(self.calls())

    def test_unavailable_track_title_is_not_invented(self):
        q = self.post('What is this song?')
        self.run_turn(q)
        self.assertEqual(q.metrics['tts_route']['decision'],'local_only')
        self.assertFalse(self.calls())

    def test_music_group_has_no_individual_owner_or_model_call(self):
        first = Comment('twitch','12345678','m1','778899','Other','この曲の名前は？',time.time())
        self.assertEqual(self.inbox.put(first),'queued')
        t = self.post('What is this song?',key='m2')
        self.assertTrue(t.audience)
        self.run_turn(t)
        self.assertEqual(t.metrics['tts_route']['decision'],'local_only')
        self.assertFalse(self.calls())

    def test_desk_add_without_viewer_data(self):
        text = 'ナゲットも追加して'
        cue = self.show().viewer(dict(source='twitch',comment=text,viewer='author')).cue
        self.desk.outputs=[dict(rank='B',reason='ナゲットは片手に収まるのがいいわね。',effect='ソースが増えると悩むわ。')]
        t = self.post(text,cue=cue)
        self.run_turn(t)
        self.assertEqual(t.metrics['desk']['source'],'model')
        self.assertEqual(self.calls(),[('desk_add','accepted',1)])
        self.assertNotIn('112233',self.desk.requests[0].decode())

    def test_desk_objection_filters_other_posts(self):
        show = self.show()
        text = 'それは絶対S'
        show.placed.update({'からあげ':'B','持込の非公開品':'C'})
        show.focus = 'からあげ'
        cue = show.viewer(dict(source='twitch',comment=text,viewer='author')).cue
        self.desk.outputs=[dict(rank='S',reason='からあげは片手に収まるのがいいわね。',effect='衣が軽いともう一つ手が伸びそうね。')]
        t = self.post(text,cue=cue)
        self.run_turn(t)
        self.assertEqual(t.metrics['desk']['source'],'model',t.metrics['desk'])
        self.assertEqual(self.calls(),[('desk_objection','accepted',1)])
        self.assertNotIn('非公開品',self.desk.requests[0].decode())

    def prior_judge(self):
        show = self.show()
        text = '相談：ゲームをあと一回遊んだ'
        cue = show.viewer(dict(source='twitch',comment=text,viewer='author')).cue
        self.desk.outputs=[dict(verdict='GRAY_SAFE',reason='ゲームの残り一回は区切りにできるわね',
                                effect='続きが始まると終わりの合図が見えにくいもの',retort='次は時計と勝負かしら')]
        t = self.post(text,cue=cue,key='judge')
        self.run_turn(t)
        with self.store.connect() as db:
            db.execute("UPDATE conversation_turns SET played=1 WHERE turn_id='judge'")
            db.execute("UPDATE comment_inbox SET status='played' WHERE turn_id='judge'")
            db.execute("UPDATE studio_inputs SET status='played',last_written=? WHERE turn_id='judge'",(time.time(),))
        show.appeals['author'] = cue.item,t.metrics['desk']['decision'],'judge',110,None
        self.clock.return_value += 6
        return show.viewer(dict(source='twitch',comment='控訴します',viewer='author')).cue

    def test_appeal_for_own_public_judgement(self):
        cue = self.prior_judge()
        self.desk.outputs=[dict(verdict='GRAY_SAFE',reason='ゲームを一回で切り上げるのは大切ね',
                               effect='続けて遊ぶと時間が過ぎるもの',retort='時計にも出番をあげてね')]
        t = self.post('控訴します',cue=cue,key='appeal')
        self.run_turn(t)
        self.assertEqual(self.calls(),[('desk_judge','accepted',1),('desk_appeal','accepted',1)])
        self.assertEqual(t.metrics['desk']['source'],'model',t.metrics['desk'])

    def test_revoked_judgement_cannot_be_sent_on_appeal(self):
        cue = self.prior_judge()
        with self.store.connect() as db:
            self.store.remove_source(db,self.receipt,time.time())
        t = self.post('控訴します',cue=cue,key='appeal')
        self.run_turn(t)
        self.assertEqual(len(self.desk.requests),1)

    def test_japanese_free_form(self):
        self.chat.outputs = [answer('薄い青に白を重ねると、朝の空みたいね。')]
        t = self.post('朝の空を絵の具で塗るなら何色を混ぜたい？')
        self.run_turn(t)
        self.assertEqual(self.calls(), [('viewer_reply','accepted',1)])
        self.assertEqual(t.metrics['tts_route']['language'],'ja')
        self.assertNotIn('Guest',self.chat.requests[0].decode())

    def test_english_and_optional_sentence(self):
        self.chat.outputs = [answer('I would pick the orange kite.'), {'extra':'It stands out against the blue sky.'}]
        t = self.post('What color would you pick for a kite and why?', extra=True)
        self.run_turn(t)
        self.assertEqual(t.metrics['tts_route']['language'],'en')
        self.assertEqual(self.calls(), [('viewer_reply','accepted',1), ('public_reply_extension','accepted',1)])
        self.assertEqual(len(self.lines),2)
        for wire in self.chat.requests:
            self.assertNotIn('Guest',wire.decode())
            self.assertNotIn('112233',wire.decode())

    def test_cancellation_no_retry(self):
        self.chat.fail = True
        t = self.post('What color would you choose for a kite?')
        ReplyGeneration(t).generate()
        self.assertTrue(t.producer_error)
        self.assertFalse(self.lines)
        self.assertEqual(self.calls(), [('viewer_reply','outcome_unknown',1)])
        with self.store.connect() as db:
            self.assertGreater(luna_budget.usage(db,time.time())['hour'],0)

    def test_removed_after_request_never_speaks(self):
        t = self.post('Tell me a fun way to fold paper.')
        self.chat.outputs = [answer('How about an origami boat?')]
        def remove():
            with self.store.connect() as db:
                db.execute('UPDATE source_events SET is_deleted=1 WHERE id=?',(self.receipt,))
        self.chat.after = remove
        ReplyGeneration(t).generate()
        self.assertFalse(self.lines)
        self.assertEqual(len(self.chat.requests),1)

    def test_send_checks_the_selected_source_again(self):
        t = self.post('Can you suggest a color for a paper plane?')
        def remove():
            with self.store.connect() as db:
                db.execute("UPDATE studio_inputs SET status='cancelled' WHERE receipt=?",(self.receipt,))
        self.chat.before = remove
        ReplyGeneration(t).generate()
        self.assertFalse(self.lines or self.chat.requests)
        self.assertEqual(self.calls(), [('viewer_reply','cancelled_before_send',0)])

    def test_no_history_or_individual_identifier_on_wire(self):
        t = self.post('What color is good for a kite?')
        t.history = [('user','private memo Axyz')]
        self.chat.outputs = [answer('Bright yellow looks great against the sky.')]
        self.assertIsNotNone(self.live.viewer(t))
        wire, = self.chat.requests
        self.assertNotIn('Axyz',wire.decode())
        self.assertNotIn('Guest',wire.decode())
        self.assertNotIn('112233',wire.decode())

    def test_missing_optout_target_never_authorizes_dispatch(self):
        t = self.post('What color would you pick?')
        twitch_privacy.preferences_path(self.store).symlink_to('missing-file')
        ReplyGeneration(t).generate()
        self.assertFalse(self.lines)
        self.assertFalse(self.chat.requests)
        self.assertFalse(self.calls())

    def test_personal_data_and_optout(self):
        for line in ('My name is Alice.', '連絡先はこれ', 'call ０９０－１２３４－５６７８',
                     'My handle is Foo', '忘れてください', 'my school is nearby', 'こんにちはGuest',
                     'https://example.org', 'こんにちは\u200b太郎', "I'm Alice.", 'I am Alice, hi!',
                     '私の学校はここ', 'うちの最寄り駅はね', '僕はヤマダです。', '私の家は公園の隣です'):
            self.assertFalse(public.permitted(line,name='Guest'),line)
        t = self.post('What color would you pick?')
        twitch_privacy._update(twitch_privacy.preferences_path(self.store),t.viewer,'12345678',
                               '!ray-off',time.time(),time.time())
        self.assertIsNone(self.live.viewer(t))
        self.assertFalse(self.chat.requests)

    def test_luna_tech_answer_does_not_name_the_old_model(self):
        from ravora.ray_self_disclosure import disclosure
        for text,lang in [('レイの仕組みはどうなってるの？','ja'), ('What is your tech stack?', 'en')]:
            previous, lines = disclosure(text,[],lang)
            self.assertIn('Gemini',previous)
            self.assertIn('Gemini',lines[0])
            new, lines = disclosure(text,[],lang,luna=True)
            self.assertIn('Luna Fast',new)
            self.assertIn('Luna Fast',lines[0])
            self.assertNotIn('Gemini',lines[0])
        t = self.post('レイの仕組みはどうなってるの？')
        self.run_turn(t)
        self.assertIn('Luna Fast',''.join(self.lines))
        self.assertFalse(self.calls())

    def test_block_at_hourly_cap_without_second_provider(self):
        self.live.limits = replace(self.live.limits,hour=1)
        turn = self.post('雨の日はどんな色の傘が好き？')
        with self.assertRaises(fixture.ProviderError):
            self.live.viewer(turn)
        self.assertFalse(self.chat.requests)
        self.assertEqual(self.calls(),[('viewer_reply','cancelled_before_send',0)])

    def test_competing_purposes_share_one_hold_and_unknown_prevents_a_reply(self):
        from concurrent.futures import ThreadPoolExecutor
        purposes = ('initiative','desk_judge','live_host_reply','viewer_reply')
        profile = luna_budget.PROFILES['viewer_reply']
        size = 1100
        cost = profile.reserve(size)
        limits = replace(self.live.limits,hour=cost)
        gate = threading.Barrier(len(purposes),timeout=5)
        jobs = {}
        for stage in purposes:
            self.assertEqual(luna_budget.PROFILES[stage],profile)
            self.store.start(stage,'cloud:fixture','')
            jobs[stage] = self.store.prepare_call(stage,'openai','stream_generate',
                dict(purpose=stage,service_tier=profile.tier,effort=profile.effort,route='ws'),
                mode='cloud',model=profile.model)

        def compete(stage):
            def valid(db, turn, purpose, amount):
                self.assertEqual((turn,purpose,amount),(stage,stage,cost))
            key = jobs[stage]
            gate.wait()
            try:
                luna_budget.reserve(self.store,key,size,profile.output_limit,1,limits,check=valid)
            except fixture.ProviderError as exc:
                self.assertEqual(str(exc),'LOCAL_LUNA_HOUR_LIMIT')
                self.store.call_state(key,'cancelled_before_send',code=str(exc))
                return 0
            self.store.call_state(key,'outcome_unknown')
            return 1

        with ThreadPoolExecutor(max_workers=len(purposes)) as pool:
            self.assertEqual(sum(pool.map(compete,purposes)),1)
        with self.store.connect() as db:
            self.assertEqual(luna_budget.usage(db,time.time())['total'],cost)
        # 新しい投稿の実際の送信直前に、前の応答不明の予約を3つの上限で照合する。
        t = self.post('What color would you pick?')
        for window in ('hour','day','total'):
            self.live.limits = replace(self.config.limits,**{window:cost})
            with self.assertRaises(fixture.ProviderError):
                self.live.viewer(t)
        self.assertFalse(self.chat.requests)
        with self.store.connect() as db:
            self.assertEqual(db.execute("""SELECT code,attempted FROM provider_calls WHERE turn_id=?
                AND provider='openai' ORDER BY rowid""",(t.turn_id,)).fetchall(),
                [(f'LOCAL_LUNA_{window}_LIMIT',0) for window in ('HOUR','DAY','TOTAL')])
            self.assertEqual(luna_budget.usage(db,time.time())['total'],cost)

    def test_judge(self):
        cue = Cue('judge','ゲームをあと一回遊んだ','その件、私が裁くよ！',tuple(VERDICTS),
                  Decision('GRAY_SAFE', ('一区切りが大切ね。','次の目標が出るもの。','タイマーはどうかしら。')),
                  owner='author')
        self.desk.outputs=[dict(verdict='GRAY_SAFE',reason='ゲームの残り一回は区切りにできるわね',
                                effect='続きが始まると終わりの合図が見えにくいもの',retort='次は時計と勝負かしら')]
        t = self.post('相談：ゲームをあと一回遊んだ',cue=cue)
        self.run_turn(t)
        self.assertEqual(t.metrics['desk']['source'],'model',t.metrics)
        self.assertEqual(self.calls(),[('desk_judge','accepted',1)])
        self.assertNotIn('112233',self.desk.requests[0].decode())

    def incident(self):
        self.inbox.twitch_moderation = twitch_moderation.suppress
        for n,letter in enumerate('QWERTYU'):
            self.clock.return_value+=.1
            self.inbox.put(Comment('twitch','12345678',str(n),'222333','ViewerName',letter,time.time()))
        return moderation.LunaReviewWorker(self.live,clock=self.clock)

    def test_review_uses_counts_and_existing_budget(self):
        worker = self.incident()
        self.review.outputs=[dict(verdict='spam',category='flood')]
        worker.run_one()
        worker.run_one()
        self.assertEqual(self.calls(), [('twitch_review','accepted',1)])
        with self.store.connect() as db:
            row = db.execute('SELECT state,verdict,reserved_microusd FROM twitch_moderation_incidents').fetchone()
            self.assertEqual(row[:2],('reviewed','spam'))
            self.assertGreater(row[2],0)
        wire, = self.review.requests
        self.assertNotIn('harassment',json.loads(wire)['text']['format']['schema']['properties']['category']['enum'])
        for forbidden in ('ViewerName','222333','"Q"','"Y"'):
            self.assertNotIn(forbidden,wire.decode())
        with self.assertRaisesRegex(ValueError,'LUNA_REVIEW_INCONSISTENT'):
            moderation.decision(dict(verdict='spam',category='harassment'))

    def test_review_refuses_when_over_monthly_cap(self):
        worker = self.incident()
        with patch('ravora.scheduled_budget.AUX_LIMIT', 0):
            worker.run_one()
        self.assertFalse(self.review.requests)
        self.assertEqual(self.calls(), [('twitch_review','cancelled_before_send',0)])


class Host(unittest.TestCase):
    allow_host = True
    setUp = Complete.setUp
    tearDown = Complete.tearDown
    post = Complete.post
    run_turn = Complete.run_turn
    calls = Complete.calls

    def test_only_current_host_turn_goes_to_the_model(self):
        turn = self.post('空に似合う風船の色は？',host=True)
        turn.history = [('user','Previous private utterance')]
        socket = self.live.sockets['program']
        socket.outputs = [answer('黄色い風船なら映えそうね。')]
        self.run_turn(turn)
        self.assertEqual(self.calls(),[('live_host_reply','accepted',1)])
        self.assertEqual(self.lines,['黄色い風船なら映えそうね。'])
        data = json.loads(socket.requests[0])['input'][-1]['content'][0]['text']
        self.assertEqual(json.loads(data),dict(message=turn.comment))
        self.assertFalse(self.chat.requests)

    def test_live_host_does_not_send_private_or_other_takes(self):
        turn = self.post('私の学校はどこか覚えてる？',host=True,key='text:'+'a'*32)
        with self.assertRaises(fixture.ProviderError):
            chat.live_host(self.live,turn)
        self.assertFalse(self.calls())

    def test_replacement_take_is_held_even_when_its_text_is_public(self):
        turn = self.post('空に似合う風船の色は？',host=True)
        turn.take = ('take',3)
        with self.assertRaises(fixture.ProviderError):
            chat.live_host(self.live,turn)
        self.assertFalse(self.calls())

    def test_live_host_revoked_before_send(self):
        turn = self.post('山道なら何色の靴が似合う？',host=True)
        def remove():
            with self.store.connect() as db:
                db.execute('UPDATE source_events SET is_deleted=1')
        self.live.sockets['program'].before = remove
        ReplyGeneration(turn).generate()
        self.assertFalse(self.live.sockets['program'].requests or self.lines)
        self.assertEqual(self.calls(),[('live_host_reply','cancelled_before_send',0)])

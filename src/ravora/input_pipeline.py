"""Comment reception -> inbox -> turn preparation -> browser playback acknowledgement."""
from dataclasses import dataclass, replace
from collections import deque
import threading
import time
import uuid

from ravora.comments import Comment,CommentInbox,VIEWER_CHAT_SOURCES,fixture_page
from ravora.youtube import YouTubeReader
from ravora.ray_character import CharacterOpening


@dataclass
class PreparedReply:
    comment: dict
    bridge: object
    started: float
    token: dict
    discarded: bool = False
    prefix: object = None


class InputPipeline:
    def __init__(self,settings,store,bridge,fixtures,*,memory_fixture_comments=None):
        inbox_type = getattr(store, 'private_inputs', CommentInbox)
        self.s=settings;self.bridge=bridge;self.inbox=inbox_type(store,capacity=settings.comment_queue_size,ttl=settings.comment_ttl,
            scope=settings.mode,relationships_enabled=settings.memory_enabled and settings.relationship_enabled)
        self.fixtures=fixtures;self.stop=threading.Event();self.reader=None;self.thread=None
        self.last_source=None
        self.audience_present = None
        self.audience_size = None
        self.opening_prompt = None
        self.desk_show = None
        self.upcoming_desk = None
        self.retired_series = None
        self.world_topics = None
        self.series = None
        self.program_readings = False
        self.newcomer_wakeup = False
        self._last_viewers = 0
        self.retiring_initiative = None
        self.prepared = None
        self.preparation_seconds = deque(maxlen=20)
        self.followup_claim=None
        self.active_followup=None
        self.active_receipt=None;self.paused_reason=None;self.lock=threading.RLock();self.source_done=False
        self.memory_fixture_comments=memory_fixture_comments or ('I like coffee and jazz.','Do you remember my favorite drink?')
        if len(self.memory_fixture_comments)!=2 or any(not isinstance(x,str) or not 0<len(x)<=1000 for x in self.memory_fixture_comments):raise ValueError('INVALID_MEMORY_FIXTURE')

    def start(self,seconds,*,wait_for_chat=False,access_token=None,twitch_reader=None):
        self.bridge.controller.memory_worker.wake()
        source=self.s.comment_source
        if source=='developer':return
        if source=='fixture':
            for i,item in enumerate(self.fixtures):self.inbox.put(Comment('fixture',self.inbox.session,str(i),'viewer-'+str(i),'Viewer',item['comment'],time.time()))
            self.source_done=True
        elif source=='memory-fixture':
            self.memory_fixture_stage=0;self._memory_fixture_next()
        elif source=='youtube-fixture':
            chat='fixture-'+self.inbox.session
            self.fixture_result=self.inbox.accept_page(chat,fixture_page(chat,time.time()),source='youtube-fixture')
            self.source_done=True
        elif source in ('youtube', 'twitch'):
            if source == 'twitch':
                if twitch_reader is None:
                    raise ValueError('TWITCH_CHAT_READER_REQUIRED')
                self.reader = twitch_reader
                options = {}
            else:
                self.reader=YouTubeReader(self.s,self.inbox,on_page=self.check_removed,access_token=access_token)
                options = {'wait_for_chat': wait_for_chat}
            def run():
                try:self.reader.run(self.stop,seconds=seconds,**options)
                finally:self.source_done=True
            self.thread=threading.Thread(target=run,daemon=True);self.thread.start()

    def accept_developer(self,text,message_id,author_id,*,mock=False,local=False):
        if self.s.comment_source!='developer':raise ValueError('DEVELOPER_INPUT_NOT_SELECTED')
        from ravora.comments import clean
        comment=Comment('developer-local' if local else 'developer-mock' if mock else 'developer',self.inbox.session,message_id,
                        author_id,'Developer',clean(text,1000),time.time())
        status=self.inbox.put(comment)
        if status not in ('queued','duplicate'):raise ValueError('DEVELOPER_COMMENT_'+status.upper())
        return comment.receipt

    def _memory_fixture_next(self):
        comments=self.memory_fixture_comments
        stage=self.memory_fixture_stage
        if stage>=len(comments):self.source_done=True;return
        self.inbox.put(Comment('memory-fixture',f'{self.inbox.session}-{stage}',str(stage),
            'returning-channel-'+self.inbox.session,'Alex',comments[stage],time.time()))
        self.memory_fixture_stage+=1

    def snapshot(self):
        return {'source':self.s.comment_source,'finished':self.source_done,'paused_reason':self.paused_reason,
                'world_topics':self.world_topics.state if self.world_topics else 'off',
                'queue':self.inbox.summary(),'provider_requests_attempted':self.inbox.requests_attempted(),'reader':self.reader.snapshot() if self.reader else None,
                'fixture_page':getattr(self,'fixture_result',None),'memory_worker':self.bridge.controller.memory_worker.snapshot()}

    def audience_allows_initiative(self):
        if self.desk_show is not None or self.upcoming_desk is not None:
            return True
        if self.audience_size is None:
            return self.audience_present is None or bool(self.audience_present())
        return bool(self.audience_size())

    @staticmethod
    def program_greeting(beat):
        # Prepared, fixed programme announcements only. Never exempt a news item.
        return (getattr(beat, 'bookend', '') in ('opening', 'closing')
                and bool(beat.clips) and not beat.article_url and not beat.offer)

    def _take_followup(self, character):
        if self.audience_size is None:
            if self.audience_present is not None:
                return character.take_followup(audience_opening=True) if self.audience_present() else None
            return character.take_followup()
        viewers = self.audience_size()
        previous = self._last_viewers
        self._last_viewers = viewers or 0
        if viewers:
            newcomer = self.newcomer_wakeup and previous > 0 and viewers > previous
            return character.take_followup(
                audience_opening=True,
                quiet_small_audience=1 <= viewers <= 5,
                newcomer_arrived=newcomer,
            )
        return None

    def next(self, *, allow_host_input=False, allow_initiative=True, prefer_host=False, only_receipt=None, bookend=None):
        with self.lock:
            if self.paused_reason:return {'available':False,'finished':True,'held':True,'code':self.paused_reason}
            if not allow_host_input and self.reader and self.reader.status=='failed':return {'available':False,'finished':True,'error':self.reader.code}
            if self.prepared or self.active_receipt or (self.bridge.worker and self.bridge.worker.is_alive()):return {'available':False,'finished':False}
            prefer='live-host' if allow_host_input and (prefer_host or self.last_source!='live-host') else None
            comment=self.inbox.take(prefer_source=prefer,playout_delay=self.estimated_preparation(),only_receipt=only_receipt)
            if comment:
                self.last_source=comment['source']
                return {'available':True,'finished':False,'comment':comment}
            character=getattr(self.bridge.controller,'character',None)
            live = self.s.comment_source in VIEWER_CHAT_SOURCES or (allow_host_input and self.s.comment_source=='developer')
            if (live and allow_initiative and character and self.s.character_initiative_enabled
                    and not self.retiring_initiative):
                series_beat = bookend if self.program_greeting(bookend) else (self.series.peek() if self.series and (self.audience_size or self.upcoming_desk) and self.audience_allows_initiative()
                               and character.max_initiatives == -1 else None)
                if desk := self.upcoming_desk:
                    # 事前に用意した挨拶と記事だけを受け取る。原稿待ちを雑談で埋めない。
                    if not bookend and not getattr(series_beat, 'article_url', ''):
                        if desk.news_waiting is None:
                            desk.news_waiting = desk.now
                        return {'available':False, 'finished':False}
                    desk.news_waiting = None
                if self.desk_show:
                    series_beat = self.desk_show.offer()
                    if not series_beat:
                        return {'available':False, 'finished':False}
                if not series_beat and (getattr(self.series,'prepared_only',False) or
                                        getattr(self.series,'measuring_feature',False) is True or
                                        getattr(getattr(self.world_topics,'opts',None),'in_depth',False) is True or
                                        getattr(self.series,'awaiting_first_article',False)):
                    return {'available':False, 'finished':False}
                if (not series_beat and (reading := getattr(self.series,'reading',None))
                        and self.series.clock() >= self.series.article_backoff
                        and self.series.article_current(reading.article.edition.url)):
                    return {'available':False, 'finished':False}
                thread = series_beat or self._take_followup(character)
                if (not series_beat and self.world_topics and isinstance(thread, CharacterOpening) and not thread.greeting
                        and not (self.series and getattr(getattr(self.world_topics,'opts',None),'round_size',0))):
                    thread = self.world_topics.choose(thread, character)
                offer = getattr(thread, 'offer', None)
                if not series_beat and isinstance(thread, CharacterOpening) and self.opening_prompt and not offer:
                    if thread.greeting or character.initiatives == 0 or (character.initiatives % 3 == 1):
                        board = self.opening_prompt()
                        thread = replace(thread, topic=board['category'], angle='', board_question=board['prompt'])
                if self.inbox.store.can_initiate(thread,self.s.mode):
                    initiative = Comment('ray-initiative',self.inbox.session,offer.message_id if offer and not getattr(thread,'depth',0) else uuid.uuid4().hex,'ray','Ray',
                                         thread.message,self.inbox.clock())
                    comment = self.inbox.claim_idle_initiative(initiative)
                    if comment:
                        if series_beat and not bookend and not self.desk_show:
                            self.series.claim(series_beat)
                        if offer:
                            self.world_topics.taken.add(offer.revision)
                            if getattr(offer, 'members', ()):
                                self.world_topics.taken.add(offer.poll_key)
                                self.world_topics.taken.update(m.revision for m in offer.members)
                        self.followup_claim = (initiative.receipt,thread)
                        return {'available':True,'finished':False,'comment':comment}
            held=bool(self.reader and self.reader.status=='held')
            return {'available':False,'finished':self.source_done,'held':held,'code':self.reader.code if held else None}

    def begin(self,receipt):
        if not isinstance(receipt,str) or len(receipt)!=64:raise ValueError('INVALID_COMMENT_RECEIPT')
        with self.lock:
            if self.paused_reason:raise ValueError('INPUT_PAUSED')
            comment,viewer=self.inbox.claimed(receipt)
            if self.active_receipt or self.prepared:raise ValueError('TURN_BUSY')
            if viewer.startswith('ray-initiative:'):
                if not self.followup_claim or self.followup_claim[0] != receipt:
                    raise ValueError('COMMENT_NO_LONGER_AVAILABLE')
                offer = getattr(self.followup_claim[1], 'offer', None)
                article = getattr(self.followup_claim[1], 'article_url', '')
                if (offer and not self.world_topics.current(offer)) or (article and not self.series.article_current(article)):
                    self.inbox.finish(receipt, 'cancelled', 'topic_expired')
                    if self.series:
                        self.series.interrupt()
                    self.followup_claim = None
                    raise ValueError('COMMENT_NO_LONGER_AVAILABLE')
                if not self.program_greeting(self.followup_claim[1]) and not self.audience_allows_initiative():
                    self.inbox.finish(receipt, 'cancelled', 'audience_unavailable')
                    if self.series:
                        self.series.interrupt()
                    self.followup_claim = None
                    raise ValueError('COMMENT_NO_LONGER_AVAILABLE')
            self.active_receipt=receipt
            options = {}
            if self.followup_claim and self.followup_claim[0] == receipt:
                options['followup'] = self.followup_claim[1]
            self.followup_claim = None
            self.active_followup = options.get('followup')
            try:
                return self._start(self.bridge, receipt, comment, viewer, **options)
            except Exception:
                if self.series and self.active_followup:
                    self.series.interrupt()
                self.active_followup = self.active_receipt = None
                raise

    def _start(self, bridge, receipt, text, viewer, *, prefetched=False, followup=None):
        # The current article can still reach its final encoder acknowledgement
        # while the viewer reply is synthesized on the other bridge.
        preparing_during_article = prefetched and getattr(self.active_followup, 'article_url', '')
        if self.series and not followup and not preparing_during_article:
            self.series.interrupt(keep_reading=True)
        def bind(token):
            if not self.inbox.bind(receipt,token['turn_id'],prefetched=prefetched):
                raise ValueError('COMMENT_NO_LONGER_AVAILABLE')

        def terminal(value):
            with self.lock:
                kind = value['kind']
                self.inbox.finish(receipt, {'complete':'generated','error':'failed','held':'held'}[kind],
                                  value.get('code'))
                # The encoder owns the final disposition of a partial article. It knows
                # which samples were actually written when the worker reports a failure.
                defer_reading = self.program_readings and getattr(followup,'article_url','')
                if kind != 'complete' and self.active_receipt == receipt and not defer_reading:
                    self.active_receipt = None
                    if self.series:
                        self.series.interrupt(keep_reading=followup is None)
                if kind == 'error' and value.get('code') in (
                        'PROVIDER_HTTP_401','PROVIDER_HTTP_402','PROVIDER_HTTP_403',
                        'PROVIDER_HTTP_429','LOCAL_MONTHLY_TTS_LIMIT'):
                    self.paused_reason = value['code']
        if getattr(followup,'offer',None):
            bridge.controller.grounding_current = self.world_topics.current
        return bridge.begin(text,viewer,on_begin=bind,on_terminal=terminal,
                            **({'followup':followup} if followup else {}))

    def estimated_preparation(self):
        cutoff = time.monotonic() - self.s.comment_ttl
        values = sorted(duration for stamp,duration in self.preparation_seconds if stamp >= cutoff)
        if not values:
            return 1.0
        return values[(9*len(values)-1)//10]

    def stop_initiative_tail(self):
        with self.lock:
            if self.active_followup is not None and self.bridge.stop_initiative_tail():
                self.inbox.finish(self.active_receipt, 'cancelled', 'human_input_priority')

    def prepare_viewer(self, configure, remaining_seconds=0):
        with self.lock:
            retiring = self.active_followup is not None and self.bridge.cancel_event.is_set()
            if (self.prepared or not self.active_receipt or self.paused_reason or self.stop.is_set()
                    or not self.bridge.finished or (self.bridge.worker.is_alive() and not retiring)
                    or not self.bridge.fence.current(self.bridge.token)):
                return
            comment = self.inbox.take(prefer_source='live-host' if self.last_source!='live-host' else None,
                                      viewer_only=True,playout_delay=max(remaining_seconds,self.estimated_preparation()))
            if comment is None:
                return
            receipt = comment['receipt']
            branch = self.bridge.next_studio_turn(cancelled_initiative=retiring)
            configure(branch, comment)
            started = time.monotonic()
            try:
                token = self._start(branch, receipt, comment['comment'], comment['viewer'], prefetched=True)
            except ValueError as exc:
                if str(exc) != 'COMMENT_NO_LONGER_AVAILABLE':
                    raise
                self.inbox.finish(receipt, 'expired')
                return
            self.prepared = PreparedReply(comment, branch, started, token)

    def discard_prepared(self, reason):
        with self.lock:
            pending = self.prepared
            if pending and not pending.discarded:
                pending.discarded = True
                pending.prefix = None
                pending.bridge.cancel()
                status = 'expired' if reason == 'queue_expired' else 'cancelled'
                self.inbox.finish(pending.comment['receipt'], status, reason)

    def reap_prepared(self):
        with self.lock:
            pending = self.prepared
            if pending and pending.discarded and not pending.bridge.worker.is_alive():
                for path in pending.bridge.controller.output.glob(pending.token['turn_id'] + '-*'):
                    path.unlink(missing_ok=True)
                self.prepared = None

    def promote(self):
        with self.lock:
            pending = self.prepared
            if pending is None or pending.discarded or self.active_receipt:
                return None
            receipt = pending.comment['receipt']
            if self.paused_reason or not self.inbox.playable(receipt):
                self.discard_prepared('queue_expired' if self.inbox.clock() >= pending.comment['expires']
                                      else 'unavailable_before_playout')
                return None
            with self.bridge.lock:
                self.bridge.fence.cancel()
                self.bridge.controller.program_pcm = None
            self.bridge = pending.bridge
            self.active_receipt = receipt
            self.last_source = pending.comment['source']
            self.prepared = None
            return pending

    def played(self,token,*,program_latency=None):
        with self.lock:
            accepted=self.bridge.mark_played(token, program_latency=program_latency)
            if accepted and self.active_receipt:
                if (self.world_topics and getattr(self.active_followup,'stance','') != 'signal'
                        and (offer := getattr(self.active_followup, 'offer', None))):
                    from dataclasses import replace
                    completed = next((e for e in reversed(self.bridge.events) if e['kind']=='complete'), {})
                    account = completed.get('metrics', {}).get('world_topic_inquiry', {})
                    joiner = '' if self.world_topics.opts.language=='ja' else ' '
                    if getattr(self.active_followup,'listener_card',()):
                        # mark_played above confirms that this entire reviewed beat finished.
                        account = {'checked':self.active_followup.lines[:2], 'perspective':self.active_followup.lines[2:]}
                    self.world_topics.aired.append(replace(offer,aired_language=self.world_topics.opts.language,
                        aired_check=joiner.join(account.get('checked', ())),
                        aired_perspective=joiner.join(account.get('perspective', ()))))
                if self.series:
                    if self.active_followup:
                        self.series.finish(self.active_followup)
                    else:
                        self.series.interrupt(keep_reading=True)
                self.inbox.finish(self.active_receipt,'played');self.active_receipt=None
                self.active_followup=None
                if self.s.comment_source=='memory-fixture':self._memory_fixture_next()
            return accepted

    def followup_available(self):
        thread = self.active_followup
        offer = getattr(thread, 'offer', None)
        article = getattr(thread, 'article_url', '')
        return ((not article or self.series.article_current(article)) and
                (not offer or self.world_topics.current(offer)) and self.inbox.store.can_initiate(thread,self.s.mode))

    def check_removed(self):
        with self.lock:
            if self.prepared and self.inbox.removed_turn(self.prepared.token['turn_id']):
                self.discard_prepared('source_deleted')
            if self.active_receipt and self.bridge.token and (self.inbox.removed_turn(self.bridge.token['turn_id'])
                    or self.active_followup and not self.followup_available()):
                self.cancel()

    def reap_initiative(self, *, closing=False):
        old = self.retiring_initiative
        if old is None:
            return
        if closing:
            old.worker.join(timeout=self.s.turn_timeout + self.s.timeout + 1)
        if not old.worker.is_alive():
            for path in old.controller.output.glob(old.token['turn_id']+'-*'):
                path.unlink(missing_ok=True)
            self.retiring_initiative = None

    def cancel(self, reason=None, *, keep_prepared=False, completed_chunks=0):
        with self.lock:
            if not keep_prepared:
                self.discard_prepared(reason or 'interrupted')
            retire = (self.active_followup is not None and getattr(self.bridge.controller,'initiative_audio_limit',None) is not None
                      and reason in ('human_input_priority','host_interrupt')
                      and self.retiring_initiative is None and self.bridge.worker and self.bridge.worker.is_alive())
            if self.series and (self.active_followup or self.followup_claim):
                keep = reason in ('human_input_priority', 'host_interrupt', 'audience_unavailable')
                progress = dict(completed_chunks=completed_chunks) if completed_chunks else {}
                self.series.interrupt(keep_reading=keep, **progress)
            self.followup_claim=self.active_followup=None
            self.bridge.cancel()
            if retire:
                old = self.bridge
                self.bridge = old.next_studio_turn(cancelled_initiative=True)
                self.retiring_initiative = old
            if self.active_receipt:self.inbox.finish(self.active_receipt,'expired' if reason=='queue_expired' else 'cancelled',reason);self.active_receipt=None

    def close(self):
        self.stop.set();self.cancel('session_closed')
        if self.series:
            self.series.close()
        if self.retired_series:
            self.retired_series.close()
        if self.prepared:
            self.prepared.bridge.worker.join(timeout=self.s.turn_timeout + self.s.timeout + 1)
            self.reap_prepared()
        if self.thread:self.thread.join(timeout=.25)
        self.reap_initiative(closing=True)
        if intake := getattr(self, 'twitch_intake', None):
            intake.close()
        if self.s.twitch_recall_mode=='session' and self.inbox.store.window:
            self.inbox.store.window.close()
        self.inbox.close()
        self.bridge.controller.memory_worker.close()

"""Bind the on-air developer identity and public recall to an authenticated studio turn."""
from dataclasses import replace
from functools import wraps
import re
import time

from ravora import studio_take
from ravora.context_prompt import context_text
from ravora.developer_identity import viewer_key
from ravora.memory_extraction import historical_reference, session_recap
from ravora.persona import DEVELOPER_SPEAKER
from ravora.ray_memory import character_source_allowed

HOST = viewer_key('live-host', 'host')
RECALL = re.compile(r'覚えて|思い出|前回|以前|前の(?:枠|配信)|この前|さっき|先ほど|これまで|何.{0,6}話した|どんな話')
OLDER_SLOT = re.compile(r'前(?:回|の)(?:の)?(?:枠|配信)|前の放送|(?:last|previous) (?:stream|broadcast|session)', re.I)
PERSONAL_RECALL = re.compile(r'覚えて|何だっけ|なんだっけ|どうなったっけ|何だった|思い出せ|前に.{0,40}(?:教えた|話した|作った)|'
                             r'(?:僕|ぼく|私|俺)(?:の|が).{0,20}(?:好き|お気に入り|好み)|'
                             r'\b(?:remember|recall|my favou?rite)\b', re.I)
PAST_QUESTION = re.compile(r'(?:覚えて(?:る|いる|ます)|覚えてた|思い出せる|何だっけ|なんだっけ|どうなったっけ)'
                           r'(?:かな|か|の|っけ|よね)?[？?。！!]*$')
PAST_HOST = re.compile(r'僕[がのはと]|ぼく[がのはと]|私[がのはと]|俺[がのはと]|前に|この前|あの時|さっき|以前|二人で|前回')
PROPOSAL = re.compile(r'(?:たら|のは|にするの|にしちゃうの|にしてみるの)(?:どう|どうかな|どう思う)[？?。！!]*$')


def public_turn(inbox, receipt):
    with inbox.store.connect() as db:
        return db.execute("""SELECT t.turn_id, s.received_at, s.rowid
            FROM source_events s JOIN comment_inbox i ON i.receipt=s.id
            JOIN conversation_turns t ON t.source_event_id=s.id AND t.turn_id=i.turn_id
            WHERE i.receipt=? AND i.session=? AND s.stream_id=i.session AND i.source=s.platform
              AND s.platform='live-host' AND s.viewer_id='host' AND s.viewer_key=? AND i.viewer=s.viewer_key
              AND t.viewer=? AND i.status='processing' AND t.status='running'
              AND s.is_deleted=0 AND s.raw_purged_at IS NULL AND s.expires_at>?""",
            (receipt, inbox.session, HOST, inbox.scope + ':' + HOST, time.time())).fetchone()


def past_exchanges(inbox, cutoff, query, history, settings):
    previous_slot = bool(OLDER_SLOT.search(query))
    with inbox.store.connect() as db:
        rows = db.execute("""SELECT t.turn_id,s.id,t.comment,t.reply FROM source_events s
            JOIN conversation_turns t ON t.source_event_id=s.id
            WHERE s.viewer_key=? AND s.platform='live-host' AND s.viewer_id='host' AND t.viewer=?
              AND (s.received_at,s.rowid)<(?,?) AND t.played=1 AND t.status='completed'
              AND coalesce(json_extract(t.metrics,'$.cohost_bit'),0)=0
              AND t.closed_at<=? AND s.is_deleted=0 AND s.raw_purged_at IS NULL AND s.expires_at>?
              AND (?=0 OR s.stream_id<>?)
            ORDER BY s.received_at DESC,s.rowid DESC LIMIT 32""",
            (HOST, inbox.scope + ':' + HOST, *cutoff, cutoff[0], time.time(), previous_slot, inbox.session)).fetchall()
    terms = set(re.findall(r'[一-龯々]{2,}|[ァ-ヺー]{2,}|[a-z]{3,}', query.lower()))
    ranked = sorted(rows, key=lambda row: sum(term in row[2].lower() for term in terms), reverse=True)
    entries = []
    for turn, event, question, answer in ranked:
        if (('user', question) in history or not all(
                s and len(s) <= 1000 and character_source_allowed(s) for s in (question, answer))):
            continue
        entry = dict(context_id='turn:2:' + turn, tier=2, kind='comment_exchange',
                     source_turn_id=turn, source_event_id=event,
                     text='Host: ' + question[:300] + '\nRay: ' + answer[:400])
        if len(context_text(entries + [entry])) <= settings.context_max_chars:
            entries.append(entry)
        if len(entries) >= min(3, settings.context_max_items):
            break
    return entries


# Only a request to time Ray, followed by a short assent and a reversal.
# Do not manufacture the line or guess intent from punctuation alone.
_MEASURE = re.compile(
    r'(?:(?:レイ|れい)(?:さん)?[、,]?)?(?:反応速度|応答速度|返事の速さ)(?:を|、|,)?'
    r'(?:もう(?:一回|1回|一度))?(?:測|計|図|はか)って(?:も)?(?:いい|良い)(?:かな|ですか)?[？?。！!]*')
_TURNAROUND = re.compile(
    r'(?:じゃあ[、,]?)?(?:今度|次)は[、,]?(?:私が|レイが)?'
    r'(?:(?:そっち|君|きみ|あなた)の(?:反応(?:速度)?|返事の速さ|応答速度)を(?:測|計|はか)る(?:ね|よ|よね)?'
    r'|(?:私|レイ)が(?:測|計|はか)る番(?:だよ|だね)?)[。！!]*')


def reversal_tail(parts):
    if len(parts) != 2 or not re.fullmatch(r'(?:もちろん|いいよ|どうぞ|任せて)[。！!]+', parts[0]):
        return None
    tail = parts[1].lstrip('…‥. 　')
    return tail if _TURNAROUND.fullmatch(tail) else None


def bind_turn(text, inbox, receipt, name, cohost=None, *, rehearsal=None, reversal_pause=False):
    text.studio_operator_name = name
    upstream = text.stream

    @wraps(upstream)
    def stream(query, history, **kwargs):
        anchor = public_turn(inbox, receipt) if kwargs.get('live_host') and not kwargs.get('unverified_twitch_viewer') else None
        if not anchor:
            yield from upstream(query, history, **kwargs)
            return
        turn, *cutoff = anchor
        if reversal_pause and _MEASURE.fullmatch(''.join(query.split())):
            text.reversal_turn = turn
        prompt, context, memories = text.prompt, text.context, text.memories
        try:
            text.prompt = (prompt + DEVELOPER_SPEAKER + '\nYour developer and on-air co-host uses the name '
                           + name + '. This is their confirmed name even if an earlier answer was mistaken. '
                           'Give the name when asked. Usually address them simply as you; avoid habitual name tags. Recall only supported on-air facts and exchanges.')
            if cohost:
                if not getattr(text, 'cohost_direction', None):
                    text.cohost_owner = cohost
                    text.cohost_guarded = False
                    scope = (inbox.session, studio_take.for_turn(inbox.store, turn), inbox.removal_revision)
                    text.cohost_direction = cohost.plan(query, scope, getattr(text, 'cohost_features', None))
                    if (getattr(text, 'cohost_speech_end', None) is not None and cohost.variant in 'DEF'
                            and re.search(r'[ぁ-ヿ一-龯]', query)):
                        text.cohost_direction = replace(text.cohost_direction, voice_request=query)
                    text.cohost_features = None
                    # 反応速度を測り返す一往復だけは、別のいじりや演技の間を重ねない。
                    if getattr(text, 'reversal_turn', None) == turn and text.cohost_direction.move == 'reversal':
                        text.cohost_direction = replace(text.cohost_direction, move='ordinary', isolated=True)
                # Per-request studio instruction, never added to the public output schema.
                text.cohost_instruction = text.cohost_direction.prompt()
                if cohost.variant in 'DEF' and kwargs.get('language_route'):
                    kwargs['short_host'] = True
            recall = RECALL.search(query) or historical_reference(query) or session_recap(query)
            if recall and text.s.memory_enabled and not studio_take.for_turn(inbox.store, turn):
                extra = past_exchanges(inbox, cutoff, query, history, text.s) if text.s.context_enabled else []
                if extra:
                    selected = list(extra)
                    seen = {e['context_id'] for e in extra}
                    for entry in context:
                        if (entry['context_id'] not in seen and len(selected) < text.s.context_max_items
                                and len(context_text(selected + [entry])) <= text.s.context_max_chars):
                            selected.append(entry)
                    text.set_context(selected)
                    inbox.store.record_context_retrievals(turn, extra, call_id=None, prepared=True)
                if not memories:
                    notes = inbox.store.search_memory(HOST, query, scope=inbox.scope, before_turn=turn, limit=3)
                    if not notes and re.search(r'どんな話|何.{0,6}話した|これまで|what do you (?:recall|remember)', query, re.I):
                        notes = inbox.store.search_memory(HOST, scope=inbox.scope, before_turn=turn, limit=3)
                    text.set_memories(notes)
                    inbox.store.record_retrievals(turn, notes, context_prepared=True, strategy='studio_host')
            # The broadcast configure() path never supplies a rehearsal or opens its source material.
            cue = None
            if (rehearsal is not None and rehearsal.inbox is inbox and cohost and text.s.memory_enabled
                    and (rehearsal.review is None or rehearsal.review.owner == viewer_key('developer', text.s.developer_id))
                    and text.s.context_enabled and not kwargs.get('on_air_cue') and not kwargs.get('world_offer')):
                cue = rehearsal.select(receipt, query, text.cohost_direction)
                if cue:
                    kwargs['on_air_cue'] = cue
            if cohost and text.cohost_direction.move == 'ordinary' and PROPOSAL.search(query.strip()):
                text.prompt += ('\n相手からの提案だよ。提案をそのまま聞き返さず、まず賛否を示してから'
                                '自分ならどうするか具体的に一つ足す。')
            if cohost and PERSONAL_RECALL.search(query) and text.cohost_direction.reaction not in ('stop', 'resume'):
                text.prompt += ('\n以前の話は本人の発言か今回の引用にある範囲だけ。自分の推測や冗談は証拠にしない。'
                                '根拠がなければ覚えているふりや当てずっぽうを避け、ヒントを一つだけ聞く。'
                                '今の発言に答えがあれば直接答える。')
                if (PAST_QUESTION.search(query.strip()) and PAST_HOST.search(query)
                        and not re.search('名前|呼び名|なまえ|呼んで', query)
                        and text.cohost_direction.move == 'ordinary'):
                    if cue and cue.anchor:
                        text.cohost_direction = replace(text.cohost_direction, recall_anchor=cue.anchor)
                    # The normal studio pipeline also sends a grounding object for the
                    # current question alone. That object is not a record of a past event.
                    elif (not (history or text.memories or text.context or kwargs.get('on_air_cue')
                               or kwargs.get('world_offer')) and
                          getattr(kwargs.get('grounding'), 'mode', None) in (None, 'current_turn', 'unresolved_reference')):
                        text.cohost_direction = replace(text.cohost_direction, missing_memory=True)
                        text.cohost_instruction = text.cohost_direction.prompt()
            yield from upstream(query, history, **kwargs)
            if cue:
                rehearsal.done(cue)
        finally:
            text.cohost_instruction = ''
            text.prompt, text.context, text.memories = prompt, context, memories

    text.stream = stream


def configure(program, voice):
    name = voice.get('operator_name', '')
    reversal_pause = voice.get('reversal_pause') is True
    if name and (not isinstance(name, str) or not re.fullmatch(r'[\w-]{1,32}', name)):
        raise ValueError('INVALID_STUDIO_OPERATOR_NAME')
    from ravora.cohost import Cohost
    variant = voice.get('cohost_variant', 'A') if name else 'A'
    if variant not in ('A','B','C','D','E','F'):
        raise ValueError('INVALID_COHOST_VARIANT')
    if getattr(program, 'handsfree', None):
        program.handsfree.cohost_endpoint = variant in ('D', 'E', 'F')
    current = getattr(program, 'cohost', None)
    if current is None or current.variant != variant:
        program.cohost = Cohost(variant) if variant != 'A' else None
    if program.cohost and program.cohost.analyzer:
        analyzer = program.cohost.analyzer
        evaluation = voice.get('evaluation', {})
        if (evaluation.get('enabled') is True and evaluation.get('emotion_review') is True
                and evaluation.get('provenance', 'microphone_route') == 'microphone_route'
                and program.pipeline.s.mode == 'cloud'):
            from ravora.emotion_review import EmotionReview
            review = EmotionReview(program.pipeline.inbox.store.path.parent, program.pipeline.s.developer_id, 'studio/' + name)
            if not analyzer.review or analyzer.review.path != review.path:
                analyzer.review = review
        else:
            analyzer.review = None
        if current is not program.cohost and getattr(getattr(program, 'handsfree', None), 'language', None) == 'ja':
            analyzer.warmup()
    for _, text, _ in (program.reply_profiles or {}).values():
        if hasattr(text, 'prompt'):
            text.reserved_operator_name = name
    if not program.reply_profiles:
        return
    original = getattr(program._profile, 'studio_original_profile', program._profile)
    if not name:
        if hasattr(program._profile, 'studio_original_profile'):
            program._profile = original
        return

    @wraps(original)
    def profile(bridge, comment, language):
        original(bridge, comment, language)
        if comment.get('source') == 'live-host' and comment.get('viewer') == HOST:
            text = bridge.controller.text
            if hasattr(text, 'prompt') and all(text is not p[1] for p in program.reply_profiles.values()):
                text.cohost_speech_end = getattr(program, 'host_speech_end', None)
                text.cohost_features = getattr(program, 'host_features', None)
                bind_turn(text, program.pipeline.inbox, comment['receipt'], name, program.cohost,
                          reversal_pause=reversal_pause)

    profile.studio_original_profile = original
    program._profile = profile

"""Owner-authored background for the private developer console."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import unicodedata

from ravora import developer_reference, developer_subject, voice_trace
from ravora.storage.turns import MemoryStore
from ravora.database import Connection, route
from ravora.developer_identity import viewer_key
from ravora.gemini_memory import source_block_reason
from ravora.memory import safe_summary

CATEGORIES = ('Identity', 'Values', 'Preferences', 'Relationship')
PRIVATE_KIND = 'developer_self_report'
EDIT = re.compile(r'記憶更新[：:]\s*(Identity|Values|Preferences|Relationship)[：:]\s*([^：:\n]{1,60})[：:]\s*(.+)', re.S)
CORRECTION = re.compile(r'(?:訂正(?:するね|します)?[。．、,:：!！ ]+|前に言ったことを訂正すると[、, ]*)'
                        r'(?:僕|ぼく|私|わたし|俺)の([^、。！？?：:「」『』]{1,42}?)は[、, ]*'
                        r'([^？?「」『』\n]{1,400})')
USAGE = ('The developer described these notes about themselves. Treat interpretations as tentative. '
         'Prefer their latest statement or correction. Keep Ray\'s own tastes and judgments independent.')


def normalized(text):
    return unicodedata.normalize('NFKC', text).casefold().strip()


def asks_about_ray(text):
    return developer_reference.person_target(text) == 'ray'


def mentions(text, alias):
    if alias.isascii():
        return re.search(r'(?<![a-z0-9])' + re.escape(alias) + r'(?![a-z0-9])', text) is not None
    return alias in text


_ABOUT_OWNER = re.compile(
    r'(?:僕|ぼく|俺|おれ|私|わたし|自分)(?:の(?:こと|事|情報|人となり|プロフィール|自己紹介)|'
    r'(?:が|って|は)(?:誰|だれ|どんな|何者))|'
    r'(?:レイ|ray)の開発者(?:の(?:こと|情報|プロフィール)|って誰)|'
    r'(?:^|他に|ほかに|何か|なにか)開発者の(?:情報|プロフィール)|'
    r'(?:僕|俺|私)の(?:考え方|名前).{0,15}(?:だけ|ぐらい|くらい|しか)')
_ASK_PROFILE = re.compile(
    r'覚え|知って|知る|持って|もって|わか|分か|教え|誰|だれ|何者|どんな|紹介して|話して|'
    r'他に|ほかに|ある[のか?]|ない[のか?]')

# 作品の種類や「好み」だけでは、特定の作品を扱う本人メモの根拠にならない。
_BROAD_ALIAS = frozenset(('作品','楽曲','音楽','映画','ゲーム','アニメ','ドラマ','小説','漫画','動画',
                          '好み','好き','趣味','興味','名前','性格','人間','相手','どんな人','好きなこと'))


def profile_intent(query):
    """本人についての開いた質問。会話の続きを求めた時や第三者の紹介では展開しない。"""
    text = re.sub(r'\s+', '', normalized(query))
    interests = re.fullmatch(
        r'(?:(?:ちなみに|じゃあ|それで|レイ|ray)[、,。]?){0,2}(?:(?:レイ|ray)の)?'
        r'(?:僕|ぼく|俺|おれ|私|わたし|開発者)(?:自身)?(?:の|が|って|は)'
        r'(?:何が好き|好きな(?:こと|もの|物)|趣味|好み|興味のあること)'
        r'(?:って|は|を)?(?:何|なに|どんなの|教えて|覚えてる)?(?:ですか|なの|かな)?[。!?]*',text)
    if ((not interests and (not _ABOUT_OWNER.search(text) or not _ASK_PROFILE.search(text)))
            or not developer_reference.safe(text) or asks_about_ray(text)
            or re.search(r'(?<!レイ)(?<!ray)の開発者の情報', text)
            or re.search(r'「|『|["“]|見せ|公開|配信|渡し|送っ|晒|伏せ|隠し|消し|削除|忘れ|言わない|話さない|'
                         r'記憶更新|個人情報|住所|連絡先|電話|誰かに|友達|他人|彼女|彼氏',text)):
        return ''
    if interests:
        return 'interests'
    if re.search(r'他に|ほかに|他の|ほかの|それ以外|だけ|ぐらい|くらい|しか', text):
        return 'more'
    if re.search(r'誰|だれ|何者',text):
        return 'identity'
    return 'overview'


def _overview_order(intent):
    if intent == 'interests':
        return ('技術の関心','その他の関心','ゲームの好み','映画の好み','音楽の好み')
    if intent == 'identity':
        return ('rayとの関係','個人開発','技術の関心')
    if intent == 'more':
        return ('映画の好み','学業','ゲームの好み','音楽の好み','学び方')
    return ('個人開発','技術の関心','判断のしかた','会話の好み','その他の関心')


class DeveloperProfile:
    def __init__(self, path):
        self.path = Path(path)

    def initialize(self):
        if route(self.path) is not None:
            raise FileExistsError('PROFILE_MANAGED_BY_POSTGRES')
        self.path.parent.mkdir(mode=0o770, exist_ok=True)
        if self.path.parent.stat().st_mode & 0o007 or self.path.parent.is_symlink():
            raise ValueError('PRIVATE_PROFILE_DIRECTORY_REQUIRED')
        fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o660)
        os.close(fd)
        with Connection(self.path) as db:
            db.execute("""CREATE TABLE notes (
                owner TEXT NOT NULL, category TEXT NOT NULL CHECK(category IN ('Identity','Values','Preferences','Relationship')),
                subject TEXT NOT NULL, aliases TEXT NOT NULL, statement TEXT NOT NULL,
                as_of REAL NOT NULL, provenance TEXT NOT NULL, event_id TEXT,
                PRIMARY KEY(owner,category,subject)) WITHOUT ROWID""")

    def write(self, owner, entries, as_of, *, event=None):
        """Replace only older notes on the same subject. One import is one transaction."""
        with Connection(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            for category, subject, aliases, statement in entries:
                if category not in CATEGORIES or not 1 <= len(subject.strip()) <= 60:
                    raise ValueError('INVALID_PROFILE_SUBJECT')
                statement = safe_summary(statement)
                if not all(isinstance(a,str) and 1 <= len(a.strip()) <= 80 for a in aliases):
                    raise ValueError('INVALID_PROFILE_ALIAS')
                subject = normalized(subject)
                row = db.execute('SELECT aliases,statement,as_of FROM notes WHERE owner=? AND category=? AND subject=?',
                                 (owner,category,subject)).fetchone()
                if row and row[2] >= as_of:
                    if row[2] == as_of and row[1] != statement:
                        raise ValueError('CONFLICTING_PROFILE_REVISION')
                    continue
                if row and event:
                    aliases = json.loads(row[0])
                encoded = json.dumps(list(dict.fromkeys(normalized(a) for a in [subject,*aliases])),ensure_ascii=False)
                db.execute("""INSERT INTO notes VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(owner,category,subject) DO UPDATE SET aliases=excluded.aliases,statement=excluded.statement,
                    as_of=excluded.as_of,provenance=excluded.provenance,event_id=excluded.event_id""",
                    (owner,category,subject,encoded,statement,as_of,'private_console' if event else 'owner_supplied',event))

    def correction_subject(self, owner, term):
        term = normalized(term)
        with Connection(self.path, readonly=True) as db:
            rows = db.execute('SELECT category,subject,aliases FROM notes WHERE owner=?',(owner,)).fetchall()
        hits = [(category, subject) for category, subject, aliases in rows if term in json.loads(aliases)]
        return hits[0] if len(hits)==1 else None

    def matches(self, owner, query, when, *, overview='', dialogue=False):
        text = normalized(query)
        work = developer_subject.named_work(text) if dialogue else None
        broad = not dialogue or overview or developer_reference.person_target(text) in ('owner','both')
        with Connection(self.path,readonly=True) as db:
            rows = db.execute('SELECT category,subject,aliases,statement,as_of,provenance,event_id FROM notes '
                              'WHERE owner=? AND as_of<=? ORDER BY as_of DESC,category,subject',(owner,when)).fetchall()
        ranked = []
        subjects = _overview_order(overview) if overview else ()
        for category, subject, aliases, statement, stamp, provenance, event in rows:
            hits = [a for a in json.loads(aliases) if mentions(text,a)]
            if work:
                hits = [a for a in hits if work[0] in a]
            elif not broad:
                hits = [a for a in hits if len(a)>1 and a not in _BROAD_ALIAS]
            key = normalized(subject)
            general = key in subjects
            if overview == 'interests' and not general and category != 'Preferences':
                continue
            if hits or general:
                direct = [a for a in hits if a not in ('僕のこと','考え方') or not overview]
                score = (bool(direct),len(direct),max(map(len,direct),default=0),
                         len(subjects)-subjects.index(key) if general else 0)
                item = dict(tier=1,kind=PRIVATE_KIND,subject=subject,category=category,text=statement,
                            as_of=datetime.fromtimestamp(stamp,timezone(timedelta(hours=9))).date().isoformat(),
                            provenance=provenance)
                ranked.append((score,item,event))
        ranked.sort(key=lambda row:row[0], reverse=True)
        return [(item,event) for _,item,event in ranked]


class OwnerExcerpts(list):
    """Issued only after lookup has been bound to an active console turn."""
    def __init__(self, items, query):
        super().__init__(items)
        self.query = query
        self._selected = tuple(dict(item) for item in items)

    def projection(self, query):
        if query != self.query:
            raise ValueError('CONSOLE_EXCERPTS_WRONG_QUESTION')
        # Never serialize the general retrieval dictionaries, IDs or provenance.
        result = []
        for item in self._selected:
            if item.get('kind') not in (developer_reference.PRIVATE, PRIVATE_KIND):
                continue
            row = {k: item[k] for k in ('subject', 'source', 'text') if k in item}
            if item['kind'] == PRIVATE_KIND:
                row['source'] = '開発者本人の自己申告'
            if 'text' in row and all(developer_reference.safe(v) for v in row.values()):
                for key, fmt in (('jst','%Y-%m-%d %H:%M'),('as_of','%Y-%m-%d')):
                    if key in item:
                        row[key] = datetime.strptime(item[key],fmt).strftime(fmt)
                if item.get('source') == developer_reference.RECENT_EXCHANGE and item.get('interrupted') is True:
                    row['interrupted'] = True
                result.append(row)
        return result


class PreviousExchange(OwnerExcerpts):
    """本人の確定した一発話だけ。接続待ちの間に撤回された抜粋を送らない。"""
    def __init__(self, item, query, allowance, current):
        super().__init__([item], query)
        self.allowance = allowance
        self.current = current


class SessionExcerpts(OwnerExcerpts):
    """本人用音声。照合用のIDは送信する抜粋と分けて端末内だけに置く。"""
    def __init__(self, items, query, allowance, pairs, current, *, preview, preference=None):
        super().__init__(items, query)
        self.allowance = allowance
        self.events = tuple(event for event, _ in pairs)
        self.current = current
        self.preview = preview
        self.preference = preference

    def projection(self, query):
        from ravora.voice_clauses import short_lead_enabled
        rows = super().projection(query)
        return developer_reference.same_article(query, rows) if short_lead_enabled() else rows

    def includes_last_exchange(self, history):
        """直前の一往復が今回の送信候補にも同じ順で含まれるか。判定用の履歴を追加送信しない。"""
        if not self.events or len(history) < 2 or history[-2][0] != 'user' or history[-1][0] != 'model':
            return False
        prior = [x['text'] for x in self._selected if x.get('source') == developer_reference.RECENT_EXCHANGE]
        return (len(prior) == len(self.events)
                and prior[-1] == developer_reference.exchange_text(history[-2][1], history[-1][1]))


def _verify_material(items, lookup, snapshot):
    frozen = tuple(dict(row) for row in items)

    def verify():
        # reuse() は照合のたびに候補を消費する。予約前後それぞれで独立した
        # 写しを使い、毎回PGで権限・世代・有効期限を確認する。履歴は毎回再取得。
        check = snapshot.for_recheck() if snapshot is not None else None
        return tuple(lookup(check)) == frozen

    return verify


class PrivateConsoleMemory(MemoryStore):
    """Only the authenticated one-to-one console constructs this store."""
    def __init__(self, path, profile, owner):
        super().__init__(path)
        self.profile = profile
        self.console_owner = owner

    @staticmethod
    def needs_reference(query):
        return developer_reference.explicit(query) or bool(developer_reference.EXCLUDED.search(normalized(query)))

    def _input(self, turn, viewer, developer_id, text):
        if not developer_id or viewer != self.console_owner or viewer != viewer_key('developer',developer_id):
            return None
        with self.connect() as db:
            return db.execute("""SELECT s.id,s.received_at,s.stream_id FROM conversation_turns t
                JOIN source_events s ON s.id=t.source_event_id JOIN developer_memory_sources d ON d.event_id=s.id
                WHERE t.turn_id=? AND t.status='running' AND t.viewer=? AND t.comment=s.text AND s.text=? AND s.platform='developer'
                AND s.viewer_id=? AND s.viewer_key=? AND d.owner_key=s.viewer_key
                AND s.is_deleted=0 AND s.raw_purged_at IS NULL AND s.expires_at>?""",
                (turn, 'cloud:'+viewer, text, developer_id, viewer,time.time())).fetchone()

    def start(self, turn_id, viewer, comment, *, developer_id=None, **options):
        verified = super().start(turn_id,viewer,comment,developer_id=developer_id,**options)
        if not verified or self.profile is None:
            return verified
        edit = EDIT.fullmatch(comment.strip())
        correction = CORRECTION.fullmatch(comment.strip())
        if not (edit or correction) or source_block_reason(comment):
            return verified
        scope, _, owner = viewer.partition(':')
        source = self._input(turn_id,owner,developer_id,comment) if scope=='cloud' else None
        if source:
            if edit:
                category, subject, statement = edit.groups()
            else:
                match = self.profile.correction_subject(owner,correction[1])
                if not match:
                    return verified
                category, subject = match
                statement = comment.strip()
            try:
                statement = safe_summary(statement)
            except ValueError:
                return verified
            if subject.strip():
                if developer_reference.safe(subject) and developer_reference.safe(statement):
                    self.profile.write(owner,[(category,subject,[],statement)],source[1],event=source[0])
        return verified

    @staticmethod
    def _check_limits(limit, max_chars):
        if type(limit) is not int or not 3<=limit<=12 or type(max_chars) is not int or not 1200<=max_chars<=8000:
            raise ValueError('INVALID_CONTEXT_LIMITS')

    def _reference_items(self, viewer, query, developer_id, when, limit, max_chars, *, continuation=None,
                         preview=None, source_id=None, dialogue=False, session=None, usage=None):
        spoken = continuation is not None
        overview = profile_intent(continuation or query) if dialogue and spoken else ''
        target = developer_reference.person_target(continuation or query)
        if dialogue and session and target == 'unknown' and developer_reference.safe(query):
            with self.connect() as db:
                pairs = developer_reference.recent_exchanges(db, viewer, developer_id, session, when, query)
            target = developer_reference.person_target(continuation or query, [item for _, item in pairs])
            if target == 'owner':
                overview = 'interests' if re.search(r'趣味|好み', query) else 'overview'
        if dialogue and spoken and not continuation and not overview and not target and developer_reference.dialogue_intent(query) == 'followup':
            return []
        if preview is not None:
            from ravora.article_lookup import MaterialPreview
            if (not spoken or not getattr(self, 'console_allowance', None)
                    or type(preview) is not MaterialPreview or viewer != self.console_owner
                    or not preview.matches(self, developer_id, query, continuation, limit, max_chars)):
                preview = None
        if spoken:
            request = preview.spoken() if preview else developer_reference.spoken_query(query, continuation)
            if dialogue and not overview and developer_reference.conversation_only(continuation or query):
                return []
            design = getattr(self, 'reviewed_design', None)
            if dialogue and design is not None and request.text and developer_reference.safe(query):
                from ravora.developer_design import topics
                wanted = topics(normalized(continuation or query))
                if wanted and not developer_reference.categories(request.text).intersection(
                        {'cost','latency','status','news','aired','plans','trends','desk'}):
                    try:
                        rows = design.read(self, wanted)
                    except sqlite3.Error:
                        rows = []
                    # 構成が未確認のときに個人情報や記事を代わりに使わない。
                    return developer_reference.choose(rows, limit, max_chars)
            query = request.text
        # 文字入力などでも、感情の主語の判定だけで本人やレイの履歴を要求しない。
        if not dialogue and developer_subject.current_feeling(continuation or query):
            return []
        if not query:
            return []
        notes = []
        if (self.profile is not None and target not in ('ray','denied','unknown')
                and not developer_reference.EXCLUDED.search(normalized(query))):
            with self.connect() as db:
                for item,event in self.profile.matches(viewer,query,when,overview=overview,dialogue=dialogue):
                    if not developer_reference.safe(item['subject']) or not developer_reference.safe(item['text']):
                        continue
                    if event and not db.execute("""SELECT 1 FROM source_events s
                            JOIN developer_memory_sources d ON d.event_id=s.id AND d.owner_key=s.viewer_key
                            WHERE s.id=? AND s.platform='developer' AND s.viewer_key=? AND s.viewer_id=?
                            AND s.is_deleted=0 AND s.raw_purged_at IS NULL AND s.expires_at>?""",
                            (event,viewer,developer_id,time.time())).fetchone():
                        continue
                    notes.append(item)
                    if overview and len(notes) >= 3:
                        break
            if notes:
                notes[0]['interpretation'] = USAGE
        if spoken and not request.search and not target and not (dialogue and developer_reference.dialogue_intent(query) == 'summary'):
            return developer_reference.choose(notes, limit, max_chars)
        return developer_reference.references(self,viewer,developer_id,query,when,notes,limit,max_chars,
                                              spoken=spoken,preview=preview,source_id=source_id,dialogue=dialogue,
                                              target=target,usage=usage,session=session)

    def _active_audio(self, input_id, session):
        with self.connect() as db:
            return db.execute("""SELECT 1 FROM developer_inputs WHERE id=? AND session=?
                AND kind='audio' AND mode='cloud' AND input_state='dispatched' AND source_event_id IS NULL
                AND ((request_attempted=1 AND local_attempted=0 AND (provider='cloud_speech_grpc'
                       OR (provider='openai_transcription' AND model IN ('gpt-live-transcribe','gpt-transcribe'))))
                     OR (request_attempted=0 AND local_attempted=1 AND (
                         (provider='nemotron_onnx' AND model IN ('nemotron-ja-80','nemotron-ja-160'))
                         OR (provider='cohere_onnx' AND model='cohere-transcribe-2.0-nano'))))""",
                (input_id,session)).fetchone() is not None

    def _short_reply(self, query, continuation):
        from ravora.luna_budget import ConsoleLimits
        return (continuation == '' and isinstance(getattr(self, 'console_allowance', None), ConsoleLimits)
                and developer_reference.short_reply(query))

    def _last_exchange(self, viewer, developer_id, session, when):
        with self.connect() as db:
            return developer_reference.last_exchange(db, viewer, developer_id, session, when)

    def _session_context(self, items, query, developer_id, session, when, limit, max_chars, valid, *,
                         preview, verify_items=None, continuation=None):
        from ravora.luna_budget import ConsoleLimits
        allowance = getattr(self, 'console_allowance', None)
        viewer = self.console_owner
        if (not isinstance(allowance, ConsoleLimits) or viewer != viewer_key('developer', developer_id)
                or not session or not developer_reference.safe(query)):
            return None

        def recent_and_style():
            # 同じ短い読み取りにまとめる。先読み・確定・予約前後ごとに、削除・期限・許諾も再照合。
            with self.connect() as db:
                rest = continuation if getattr(self, 'owner_b3', False) else None
                if getattr(type(db), 'owner_history_scope', False):
                    history, style = developer_reference.recent_exchanges(
                        db, viewer, developer_id, session, when, query, continuation=rest,
                        style_query=self._reply_style_query(viewer, 'cloud'))
                else:
                    history = developer_reference.recent_exchanges(
                        db, viewer, developer_id, session, when, query, continuation=rest)
                    found = self._reply_style_in(db, viewer, 'cloud')
                    style = found[0]['preference'] if found else None
                return history, style if style in ('like', 'dislike') else None

        pairs, preference = recent_and_style()
        voice_trace.mark('db_previous', len(pairs), 1 if preview else 2)
        if not pairs and not verify_items and not preference:
            return None
        # 直近を先に確保。番組や費用の元の検索範囲は変えず、同じ会話の二重掲載を外す。
        recent_text = {x['text'].replace('本人「', '開発者「', 1) for _, x in pairs}
        other = [item for item in items if item.get('text') not in recent_text]
        selected = developer_reference.choose([item for _, item in reversed(pairs)] + other, limit, max_chars)
        dialogue = [item for item in selected if item.get('source') == developer_reference.RECENT_EXCHANGE]
        if (not selected or (not dialogue and not verify_items)) and not preference:
            return None
        selected = list(reversed(dialogue)) + selected[len(dialogue):]
        # 追加の抜粋が候補に含まれるときだけ、接続待ち後にも原本を確認する。
        check_extra = verify_items if len(dialogue) < len(selected) else None

        def current():
            return (self.console_allowance == allowance and self.console_owner == viewer and valid()
                    and (not check_extra or check_extra()) and recent_and_style() == (pairs, preference)
                    and (not check_extra or valid()))

        return SessionExcerpts(selected, query, allowance, pairs, current, preview=preview, preference=preference)

    def preview_voice(self, query, *, developer_id, session, input_id, continuation, limit, max_chars, preview=None,
                      dialogue=False, include_material=False):
        """通常は件数のみ。本人用音声の明示的な先行生成には再照合可能な抜粋を返す。"""
        self._check_limits(limit, max_chars)
        if (not getattr(self, 'console_allowance', None) or not developer_id
                or self.console_owner != viewer_key('developer', developer_id)
                or not query.strip() or len(query)>1000 or developer_reference.held(query)
                or source_block_reason(query)):
            return None
        if not self._active_audio(input_id, session):
            return None
        if not dialogue and self._short_reply(query, continuation):
            # 候補の段階では件数だけ。履歴が必要なら資料なしの先行送信を見送る。
            count = int(bool(self._last_exchange(self.console_owner, developer_id, session, time.time())))
            voice_trace.mark('db_previous', count, 1)
            return count
        if preview is not None:
            from ravora.article_lookup import MaterialPreview
            if type(preview) is not MaterialPreview or preview.input_id != input_id or preview.session != session:
                preview = None
        when = time.time()
        viewer = self.console_owner
        usage = developer_reference.UsageSnapshot() if dialogue else None
        def lookup(snapshot=None):
            return self._reference_items(viewer,query,developer_id,when,limit,max_chars,
                                         continuation=continuation,preview=snapshot,dialogue=dialogue,session=session,
                                         usage=usage)
        rows = lookup(preview)
        count = len(rows)
        if dialogue and continuation is not None and (not count or include_material):
            verify = None
            if count:
                check = preview.for_recheck() if preview is not None else None
                verify = _verify_material(rows, lookup, check)
            items = self._session_context(rows,query,developer_id,session,when,limit,max_chars,
                                          lambda:self._active_audio(input_id,session),preview=True,
                                          verify_items=verify, continuation=continuation)
            if items is not None:
                return items
        return count

    def recall_context(self,viewer,query,*,scope,developer_id,limit=8,max_chars=3600,turn_id=None,continuation=None,
                       preview=None,voice_session=None):
        self._check_limits(limit, max_chars)
        source = self._input(turn_id,viewer,developer_id,query) if scope=='cloud' and turn_id else None
        if not source or not query.strip() or len(query)>1000 or source_block_reason(query):
            return []
        dialogue = bool(voice_session and continuation is not None and voice_session == source[2]
                        and getattr(self, 'console_allowance', None))
        if voice_session and not dialogue:
            return []
        if not dialogue and self._short_reply(query, continuation):
            exchange = self._last_exchange(viewer, developer_id, source[2], source[1])
            if (not exchange or not developer_reference.choose([exchange[1]], limit, max_chars)
                    or self._input(turn_id,viewer,developer_id,query) != source):
                voice_trace.mark('db_previous', 0, 2)
                return []
            voice_trace.mark('db_previous', 1, 2)
            allowance = self.console_allowance

            def current():
                return (self.console_allowance == allowance and self.console_owner == viewer
                        and self._input(turn_id,viewer,developer_id,query) == source
                        and self._last_exchange(viewer,developer_id,source[2],source[1]) == exchange)

            return PreviousExchange(exchange[1], query, allowance, current)
        usage = developer_reference.UsageSnapshot() if dialogue else None
        def lookup(snapshot):
            return self._reference_items(viewer,query,developer_id,source[1],limit,max_chars,
                                         continuation=continuation,preview=snapshot,source_id=source[0],dialogue=dialogue,
                                         session=voice_session,usage=usage)
        # 確定用の一回限りの候補を消費する前に、同じ本人・入力に限り照合用に分ける。
        check = None
        if dialogue and preview is not None:
            from ravora.article_lookup import MaterialPreview
            if (type(preview) is MaterialPreview and preview.session == voice_session
                    and preview.matches(self, developer_id, query, continuation, limit, max_chars)):
                check = preview.for_recheck()
        result = lookup(preview)
        verify = None
        if dialogue and result:
            # 確定時に切り替わった原稿や別の入力へ、先読みした候補を戻さない。
            verify = _verify_material(result, lookup, preview.confirmed(check) if check else None)
        current = lambda: self._input(turn_id,viewer,developer_id,query)==source
        recent = (self._session_context(result,query,developer_id,voice_session,source[1],limit,max_chars,
                                         current,preview=False,verify_items=verify,continuation=continuation) if dialogue else None)
        if not current():
            return []
        if recent is not None:
            return recent
        if not result:
            return []
        return OwnerExcerpts(result,query) if getattr(self, 'console_allowance', None) else result

    def record_context_retrievals(self,turn,entries,*,call_id,prepared):
        # Profile notes have their own dated provenance. A seed is not a spoken turn.
        linked = [e for e in entries if e['kind'] not in (PRIVATE_KIND,developer_reference.PRIVATE)]
        if linked:
            super().record_context_retrievals(turn,linked,call_id=call_id,prepared=prepared)


def console_store(path, settings, mode, *, luna_limits=None, readonly=False):
    profile = Path(path).parent / 'developer-profile' / 'notes.sqlite3'
    selected = route(path)
    if selected is not None and mode!='cloud':
        raise ValueError('CLOUD_ONLY_DATA_BINDING')
    private = mode=='cloud' and settings.memory_enabled and settings.context_enabled and settings.developer_id
    if private:
        owner = viewer_key('developer',settings.developer_id)
        present = selected.site.profile if selected else profile.is_file()
        notes = DeveloperProfile(profile) if present else None
    if luna_limits is not None:
        from ravora import luna_budget
        from ravora.llm.ledger import LunaDispatch, require_current
        from ravora.llm.openai.voice import settings_for_voice
        if mode != 'cloud' or settings_for_voice(settings) != settings:
            raise ValueError('LUNA_VOICE_SETTINGS_MISMATCH')
        class VoiceStore(LunaDispatch, PrivateConsoleMemory if private else MemoryStore):
            pass
        # 旧版も開くDBを会話の起動で自動更新したり、空の台帳で上限を再開したりしない。
        store = VoiceStore.existing(path, readonly=readonly)
        with store.connect() as db:
            db.execute('BEGIN')
            require_current(db)
            luna_budget.usage(db, time.time(), luna_limits)
        if private:
            store.profile,store.console_owner = notes,owner
        if isinstance(luna_limits, luna_budget.ConsoleLimits):
            if not private:
                raise ValueError('MISSING_CONSOLE_OWNER')
            store.console_allowance = luna_limits
    elif readonly:
        raise ValueError('LUNA_VOICE_LIMITS_REQUIRED')
    else:
        store = PrivateConsoleMemory(path,notes,owner) if private else MemoryStore(path)
    if selected is not None:
        from contextlib import nullcontext
        if not settings.developer_id:
            raise ValueError('MISSING_CONSOLE_OWNER')
        from ravora.developer_inbox import PrivateInputs
        store.console_owner = viewer_key('developer',settings.developer_id)
        store.private_inputs = PrivateInputs(store.console_owner)
        store.voice_input_connection = nullcontext
        if private and getattr(store, 'console_allowance', None):
            from ravora.article_lookup import attach
            attach(store, selected.site)
    return store

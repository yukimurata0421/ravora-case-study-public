"""Owner-authored background for the private developer console."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import time
import unicodedata

from ravora import developer_reference
from ravora.conversation import MemoryStore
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
    own = re.search(r'僕|ぼく|私|わたし|俺|開発者|\b(my|mine|our)\b', text)
    return not own and bool(re.search(
        r'(?:レイ|れい|ray|あなた)(?:自身)?(?:は|が|の).{0,45}(?:好き|好み|価値観|生まれ|出身|理由|思う)|'
        r'\byour (?:favo[u]?rite|taste|preference|opinion)|\bdo you (?:like|prefer)\b', text))


def mentions(text, alias):
    if alias.isascii():
        return re.search(r'(?<![a-z0-9])' + re.escape(alias) + r'(?![a-z0-9])', text) is not None
    return alias in text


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

    def matches(self, owner, query, when):
        text = normalized(query)
        with Connection(self.path,readonly=True) as db:
            rows = db.execute('SELECT category,subject,aliases,statement,as_of,provenance,event_id FROM notes '
                              'WHERE owner=? AND as_of<=? ORDER BY as_of DESC,category,subject',(owner,when)).fetchall()
        ranked = []
        for category, subject, aliases, statement, stamp, provenance, event in rows:
            hits = [a for a in json.loads(aliases) if mentions(text,a)]
            if hits:
                score = (len(hits),max(map(len,hits)))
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
            if 'text' in row and all(developer_reference.safe(v) for v in row.values()):
                for key, fmt in (('jst','%Y-%m-%d %H:%M'),('as_of','%Y-%m-%d')):
                    if key in item:
                        row[key] = datetime.strptime(item[key],fmt).strftime(fmt)
                result.append(row)
        return result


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
            return db.execute("""SELECT s.id,s.received_at FROM conversation_turns t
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

    def recall_context(self,viewer,query,*,scope,developer_id,limit=8,max_chars=3600,turn_id=None):
        if type(limit) is not int or not 3<=limit<=12 or type(max_chars) is not int or not 1200<=max_chars<=8000:
            raise ValueError('INVALID_CONTEXT_LIMITS')
        source = self._input(turn_id,viewer,developer_id,query) if scope=='cloud' and turn_id else None
        if not source or not query.strip() or len(query)>1000 or source_block_reason(query):
            return []
        notes = []
        if (self.profile is not None and not asks_about_ray(normalized(query))
                and not developer_reference.EXCLUDED.search(normalized(query))):
            with self.connect() as db:
                for item,event in self.profile.matches(viewer,query,source[1]):
                    if not developer_reference.safe(item['subject']):
                        continue
                    if event and not db.execute("""SELECT 1 FROM source_events s
                            JOIN developer_memory_sources d ON d.event_id=s.id AND d.owner_key=s.viewer_key
                            WHERE s.id=? AND s.platform='developer' AND s.viewer_key=? AND s.viewer_id=?
                            AND s.is_deleted=0""",(event,viewer,developer_id)).fetchone():
                        continue
                    notes.append(item)
            if notes:
                notes[0]['interpretation'] = USAGE
        result = developer_reference.references(self,viewer,developer_id,query,source[1],notes,limit,max_chars)
        if not result or self._input(turn_id,viewer,developer_id,query)!=source:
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
    return store

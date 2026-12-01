"""Recording boundaries belong to the authenticated studio, independently of the stream."""
import json
import re


def status(inbox):
    with inbox.store.connect() as db:
        number, = db.execute('SELECT coalesce(max(number),0) FROM studio_takes WHERE session=?',
                             (inbox.session,)).fetchone()
    return {'session': inbox.session, 'number': number}


def start(program, request_id, session, previous):
    from ravora.developer_http import RequestError
    if (not isinstance(request_id, str) or not re.fullmatch('[0-9a-f]{32}', request_id)
            or type(previous) is not int or previous < 0):
        raise RequestError('INVALID_TAKE')
    inbox = program.pipeline.inbox
    if session != inbox.session:
        raise RequestError('TAKE_CHANGED', 409)
    with program.lock, inbox.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        number, = db.execute('SELECT coalesce(max(number),0) FROM studio_takes WHERE session=?',
                             (session,)).fetchone()
        saved = db.execute('SELECT number FROM studio_takes WHERE session=? AND request_id=?',
                           (session, request_id)).fetchone()
        if saved:
            return {'session': session, 'number': number}
        if previous != number:
            raise RequestError('TAKE_CHANGED', 409)
        if program.stopped.is_set() or program.slot_draining:
            raise RequestError('PROGRAM_STOPPED', 409)
        if db.execute("""SELECT 1 FROM comment_inbox WHERE session=? AND source='live-host'
            AND status IN ('queued','claimed','processing','generated') LIMIT 1""", (session,)).fetchone():
            raise RequestError('HOST_COMMENT_BUSY', 409)
        db.execute('INSERT INTO studio_takes(session,number,request_id) VALUES(?,?,?)',
                   (session, number + 1, request_id))
    return {'session': session, 'number': number + 1}


def for_turn(store, turn_id):
    with store.connect() as db:
        return db.execute("""SELECT m.session,m.number FROM comment_inbox i JOIN studio_take_inputs m USING(receipt)
            WHERE i.turn_id=? AND i.source='live-host'""", (turn_id,)).fetchone()


def within_take(store, take, notes, turn_id):
    """Only use already eligible notes whose complete provenance belongs to this take."""
    if not notes:
        return []
    with store.connect() as db:
        eligible = {key for (key,) in db.execute("""SELECT s.memory_id FROM memory_sources s
            JOIN source_events e ON e.id=s.event_id
            JOIN conversation_turns current ON current.turn_id=?
            JOIN source_events anchor ON anchor.id=current.source_event_id
            LEFT JOIN studio_take_inputs m ON m.receipt=s.event_id
            WHERE s.memory_id IN (SELECT value FROM json_each(?))
            GROUP BY s.memory_id HAVING min(CASE WHEN m.session=? AND m.number=?
                 AND e.viewer_key=anchor.viewer_key AND e.is_deleted=0
                 AND (e.received_at,e.rowid)<(anchor.received_at,anchor.rowid) THEN 1 ELSE 0 END)=1""",
            (turn_id, json.dumps([n['memory_id'] for n in notes]), *take))}
    return [n for n in notes if n['memory_id'] in eligible]


ANSWER_FIRST = (
    "Answer the co-host's latest message in the first sentence. For a new question, give the "
    "requested item, decision or action before any callback. A second sentence may add your own "
    "playful aside. Use earlier dialogue to resolve references; do not redo an earlier answer. "
    "Treat a suggested prop as a suggestion until someone actually introduces or uses it."
)

_NAME_QUESTION = re.compile(
    r"\b(?:what(?:'s| is| was) my (?:name|nickname)|who am i|what do you call me|"
    r"(?:remember|know|tell me|say) my (?:name|nickname))\b|"
    r"(?:私|僕|ぼく|俺|わたし)の(?:名前|なまえ|呼び名)|(?:私|僕|俺)を(?:なんて|何て)呼", re.I)


def address_on_cooldown(name, query, recent):
    if not name or _NAME_QUESTION.search(query):
        return False
    # Hearing the name in third person also makes an immediate vocative sound repetitive.
    mention = re.compile(r'(?<![a-z0-9_])' + re.escape(name) + r'(?![a-z0-9_])', re.I)
    return any(mention.search(line) for role, line in recent if role == 'model')


def without_address(line, name):
    """Remove standalone direct address; retain names in quotes, facts and possessives."""
    word = re.escape(name) + r'(?:さん|ちゃん|くん)?'
    def medial(match):
        # Preserve an appositive such as "my sister, Yuki, makes coffee".
        if re.search(r"\b(?:sister|brother|friend|cat|dog|chef|barista|colleague|partner)\s*$",
                     match.string[:match.start()], re.I):
            return match.group()
        return ''

    spans = re.split(r'("[^"]*"|“[^”]*”|「[^」]*」|『[^』]*』)', line)
    for i in range(0, len(spans), 2):
        text = spans[i]
        # An exclamation can be its own vocative sentence: "Yuki! The cat is back."
        text = re.sub(r'(^|(?<=[.!?。！？])\s+)'+word+r'[!！]+\s*(?=\S)', r'\1', text, flags=re.I)
        text = re.sub(r'(^|(?<=[.!?。！？])\s+)'+word+r'[,、]\s*', r'\1', text, flags=re.I)
        text = re.sub(r'[,、]\s*'+word+r'(?=[.,:;!?、。！？]|$)', medial, text, flags=re.I)
        text = re.sub(r'(\b(?:thanks|thank you|hey|okay|sorry))\s+'+word+r'(?=[,.!?]|$)',
                      r'\1', text, flags=re.I)
        spans[i] = text
    return ''.join(spans).strip() or line

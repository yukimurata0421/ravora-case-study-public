"""本人用ニュースの補足候補。CPUで順位を計算し、本文は常に現在の限定ビューから読む。"""

from collections import Counter, deque
from hashlib import sha256
import hmac
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import time

from ravora import developer_reference as dr, voice_trace

# 既存の語句検索は全期間のまま。追加のCPU索引だけを直近の再生分に制限する。
_MAX_ROWS = 1024
_TTL = 8
_SOURCE = '配信で読み上げた記事'
_WINDOW = 'SELECT epoch,checked_at,valid_through FROM ray_article_window_v1()'
_ROWS = 'SELECT spoken,title,passage FROM ray_console_articles'
_VOCABULARY_SHA256 = '0a94ac9a0a02c067bdef25b72ae9f4ee33f48f552e55988d444f6d25eeb1d062'
_ENCODER_SHA256 = 'bd07545fa4eb8e7765939536944da1138a7e61441d81633adfa1faf218df6bb1'
_FILES = {
    'tokenizer.json': _VOCABULARY_SHA256,
    'model_int8.onnx': _ENCODER_SHA256,
}


class _Encoder:
    """Ruri v3 30M、INT8。モデルと辞書は読み取り専用。取得やGPUへの切替はしない。"""

    def __init__(self, directory):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        def read(name):
            raw = (Path(directory) / name).read_bytes()
            if sha256(raw).hexdigest() != _FILES[name]:
                raise ValueError('ARTICLE_MODEL_MISMATCH')
            return raw

        self.np = np
        self.tokenizer = Tokenizer.from_buffer(read('tokenizer.json'))
        self.tokenizer.enable_truncation(max_length=256)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = opts.inter_op_num_threads = 1
        opts.add_session_config_entry('session.intra_op.allow_spinning', '0')
        self.model = ort.InferenceSession(read('model_int8.onnx'), opts, providers=['CPUExecutionProvider'])
        if self.model.get_providers() != ['CPUExecutionProvider']:
            raise RuntimeError('CPU_REQUIRED')

    def __call__(self, text, *, query=False):
        np = self.np
        prefix = '検索クエリ: ' if query else '検索文書: '
        ids = np.array([self.tokenizer.encode(prefix + text).ids], dtype=np.int64)
        try:
            result, = self.model.run(['last_hidden_state'], dict(input_ids=ids, attention_mask=np.ones_like(ids)))
        except Exception as exc:
            # ONNX Runtimeの実行エラーはRuntimeErrorを継承しないものもある。
            raise RuntimeError('ARTICLE_ENCODING_FAILED') from exc
        vector = result[0].mean(axis=0)
        norm = np.linalg.norm(vector)
        if not np.isfinite(norm) or norm < 1e-7:
            raise ValueError('EMPTY_ARTICLE_VECTOR')
        return vector / norm


def _topic(query):
    if (not isinstance(query, str) or not 4 <= len(query) <= 1000 or not dr.safe(query)
            or not re.search(r'記事|ニュース|特集', query)
            or re.search(r'一つ前|ひとつ前|前の記事|直前|さっき|(?:この|その|あの|別の)(?:記事|ニュース|特集)|以外|除いて', query)):
        return ''
    # 訂正より前の話題は補完しない。引用内の語は切らない。
    start = 0
    for match in re.finditer(r'「[^」]*」|『[^』]*』|じゃなくて|ではなく(?:て)?|じゃなく、', query):
        if match[0][0] not in '「『':
            start = match.end()
    topic = re.sub(r'のニュース(?:を(?:教(?:え(?:て)?)?)?)?[。?!？]*$', '', query[start:]).strip()
    return topic if len(topic) >= 2 else ''


def _identity(title, passage):
    if (not dr.safe(title) or not dr.safe(passage) or not dr.safe(title + '。' + passage)):
        return None
    return sha256(json.dumps([title, passage], ensure_ascii=False).encode()).digest()


def _valid(indexed, actual):
    return (indexed and actual and indexed[0] == actual[0] and indexed[1] <= actual[1]
            and (indexed[2] is None or actual[1] < indexed[2]))


class ArticleSemantic:
    """会話用ストア1個に対応。索引には文書ベクトル・時刻・照合値のみを持つ。"""

    def __init__(self, store, encoder, *, view_only=False):
        self.store = store
        self.owner = store.console_owner
        self.candidates = store.article_candidates
        self.cache = getattr(self.candidates, 'cache', None)
        self.encoder = encoder
        self.stats = Counter()
        self.view_only = view_only
        self._recent = deque(maxlen=8)
        # 同じ時刻の別記事や、同じ番号が別記事を指す索引との混用を防ぐ。
        self._secret = os.urandom(32)
        self.keys = ()
        self.stamp = None

    def prepare(self):
        with self.store.connect() as db:
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            db.execute("SET LOCAL statement_timeout='2000ms'")
            db.execute("SET LOCAL lock_timeout='70ms'")
            if not self.view_only:
                self.stamp = db.execute(_WINDOW).fetchone()
                if not self.stamp:
                    return False
            rows = db.execute(_ROWS + ' ORDER BY spoken DESC LIMIT ?', (_MAX_ROWS,)).fetchall()
        # 推論中にDB接続を占有しない。索引を外部ファイルにもRedisにも保存しない。
        keys, vectors = [], []
        for clock, title, passage in rows:
            signature = _identity(title, passage)
            if not signature or not isinstance(clock, (int, float)) or clock <= 0 or not math.isfinite(clock):
                continue
            keys.append((clock, signature))
            vectors.append((self.encoder(title) + self.encoder(title + '。' + passage)) * .5)
        if not keys:
            return False
        self.vectors = self.encoder.np.stack(vectors)
        self.keys = tuple(keys)
        self.stats['prepared'] = len(keys)
        return True

    def _active(self):
        return (self.keys and self.owner == self.store.console_owner
                and self.store.article_candidates is self.candidates
                and getattr(self.candidates, 'owner', self.owner) == self.owner)

    def _cached(self, key, now):
        for previous, at, ids in reversed(self._recent.copy()):
            if previous == key and 0 <= now - at < _TTL:
                self.stats['memory_hit'] += 1
                return ids
        if self.cache:
            raw = self.cache.call('vector_lookup', lambda db: db.getrange(key, 0, 46) or None)
            if isinstance(raw, bytes) and len(raw) in (42, 44, 46):
                tag, data = raw[:32], raw[32:]
                if (hmac.compare_digest(tag, hmac.digest(self._secret, key.encode() + data, 'sha256'))
                        and 0 <= now - struct.unpack('!d', data[:8])[0] < _TTL):
                    self.stats['redis_hit'] += 1
                    return [n for (n,) in struct.iter_unpack('!H', data[8:])]
            if raw:
                self.stats['invalid_cache'] += 1

    def _rank(self, topic, span, current):
        began = time.monotonic()
        data = json.dumps([self.owner, topic, span], ensure_ascii=False).encode()
        key = (self.cache.prefix if self.cache else '') + 'semantic:v1:' + hmac.digest(
            self._secret, data, 'sha256').hex()
        ids = self._cached(key, began)
        if ids is None:
            np = self.encoder.np
            vector = self.encoder(topic, query=True)
            scores = np.einsum('ij,j->i', self.vectors, vector)
            ids = []
            for pos in np.argsort(-scores, kind='stable'):
                if span is None or span[0] <= self.keys[pos][0] < span[1]:
                    ids.append(int(pos))
                    if len(ids) == 3:
                        break
            self.stats['search'] += 1
            if not current() or not self._active():
                return []
            if ids and self.cache:
                data = struct.pack('!d', began) + b''.join(struct.pack('!H', i) for i in ids)
                raw = hmac.digest(self._secret, key.encode() + data, 'sha256') + data
                self.cache.call('vector_write', lambda db: db.set(key, raw, ex=_TTL))
            self._recent.append((key, began, ids))
            voice_trace.mark('db_search', len(ids), round(1000 * (time.monotonic() - began), 3), 7)
        else:
            voice_trace.mark('db_cache', len(ids), round(1000 * (time.monotonic() - began), 3), 7)
        return ids

    def prefetch(self, db, fragment, span, *, current):
        """候補の番号だけを先に計算。後続の本文取得・送信許可を保証しない。"""
        topic = _topic(fragment)
        if not topic or not self._active() or not current() or span == (0, 0):
            return False
        return bool(self._rank(topic, span, current)) and current()

    def _read(self, db, ids, span):
        # epoch がない限定ビューでも、時刻だけでは同一性を判定しない。
        keys = [self.keys[i] for i in ids]
        clocks = list({t for t, _ in keys})
        sql = _ROWS + ' WHERE spoken=ANY(?::float8[])'
        params = [clocks]
        if span is not None:
            sql += ' AND spoken>=? AND spoken<?'
            params.extend(span)
        with db.connection.transaction():
            if not self.view_only and not _valid(self.stamp, db.execute(_WINDOW).fetchone()):
                self.stats['stale'] += 1
                return []
            rows = db.execute(sql + ' LIMIT 25', params).fetchall()
        if len(rows) > 24:
            return []
        found = {}
        for clock, title, passage in rows:
            key = (clock, _identity(title, passage))
            if key in found:
                return []
            found[key] = (title, passage)
        if any(key not in found for key in keys) or not self._active():
            self.stats['changed'] += 1
            return []
        return [(key[0], *found[key]) for key in keys]

    def supplement(self, db, query, span, items):
        """語句で見つかった元の資料は残す。最大3件まで再照合した記事で補う。"""
        topic = _topic(query)
        if not topic or not self._active() or span == (0, 0):
            return
        try:
            ids = self._rank(topic, span, self._active)
            if not ids:
                return
            rows = self._read(db, ids, span)
        except (sqlite3.Error, OSError, ValueError, RuntimeError):
            self.stats['fallback'] += 1
            voice_trace.mark('db_fallback')
            return
        if not rows:
            return
        # 語句の1位と他の種類の資料の順位を固定。照会時刻・本文はentry内で一体に扱い、
        # material() が最後に使う既存の並べ替えキーだけを記事の枠として再利用する。
        slots = sorted((i for i, row in enumerate(items) if row[2]['source'] == _SOURCE),
                       key=lambda i: items[i][:2], reverse=True)
        existing = {items[i][2]['text'].partition('。')[0]: items[i][2] for i in slots}
        selected = {}
        if existing:
            first = next(iter(existing))
            selected[first] = existing[first]
        for stamp, title, body in rows:
            if title in selected:
                continue
            if title in existing:
                selected[title] = existing[title]
            else:
                text = title + '。' + dr.clipped(body, ())
                if not dr.safe(text):
                    continue
                selected[title] = dr.entry(_SOURCE, text, stamp)
                self.stats['added'] += 1
            if len(selected) == 3:
                break
        # 既存の他の候補も捨てない。追加枠は重み0の資料よりも後に置く。
        for rank, entry in enumerate((selected | existing).values()):
            if rank < len(slots):
                i = slots[rank]
                items[i] = (*items[i][:2], entry)
            else:
                items.append((-1 - rank, 0, entry))


_SCRIPTS = 'SELECT slot,title,publisher,sentences,feature FROM ray_console_scripts'
_SCRIPT_WINDOW = '''SELECT a.epoch,a.checked_at,a.valid_through,s.epoch
                    FROM ray_article_window_v1() a CROSS JOIN ray_script_window_v1() s'''


class PreparedSemantic(ArticleSemantic):
    """再生済み本文の候補が一つもない時だけ、準備済み原稿を独立に検索する。"""

    @staticmethod
    def document(row, *, selected=None):
        slot, title, publisher, sentences, feature = row
        if not (isinstance(sentences, list) and isinstance(publisher, (str, type(None)))
                and type(slot) is int and slot > 0 and type(feature) is bool):
            return
        passage = ' '.join(s for s in sentences if isinstance(s, str))
        if not passage.strip():
            return
        body = ((publisher or '') + ' ' + passage).strip()
        if selected is not None:
            key = (slot, sha256(json.dumps([title, body], ensure_ascii=False).encode()).digest(), feature)
            if key not in selected:
                return
        signature = _identity(title, body)
        if signature:
            return (slot, signature, feature), title, body

    def prepare(self, article_stamp=None):
        with self.store.connect() as db:
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            db.execute("SET LOCAL statement_timeout='2000ms'")
            db.execute("SET LOCAL lock_timeout='70ms'")
            if not self.view_only:
                # 記事を調べてから原稿を開くまでに放送済み記事が増えていないことも確認。
                self.stamp = db.execute(_SCRIPT_WINDOW).fetchone()
                if not _valid(article_stamp, self.stamp) or self.stamp[3] is None:
                    return False
            rows = db.execute(_SCRIPTS + ' ORDER BY slot DESC,title LIMIT ?', (_MAX_ROWS,)).fetchall()
        keys, vectors = [], []
        for row in rows:
            document = self.document(row)
            if document:
                key, title, body = document
                keys.append(key)
                vectors.append((self.encoder(title) + self.encoder(title + '。' + body)) * .5)
        if not keys:
            return False
        self.vectors = self.encoder.np.stack(vectors)
        self.keys = tuple(keys)
        self.stats['scripts'] = len(keys)
        return True

    def _read(self, db, ids, span):
        # 1枠に原稿が多数あるので、時刻に加えて本文と見出し・出典・特集フラグを照合。
        keys = [self.keys[i] for i in ids]
        clocks = sorted({key[0] for key in keys})
        if span and any(not span[0] <= slot < span[1] for slot in clocks):
            return []
        with db.connection.transaction():
            if not self.view_only:
                stamp = db.execute(_SCRIPT_WINDOW).fetchone()
                if not _valid(self.stamp, stamp) or self.stamp[3] != stamp[3]:
                    self.stats['stale'] += 1
                    return []
            rows = db.execute(_SCRIPTS + ' WHERE slot=ANY(?::bigint[]) LIMIT ?',
                              (clocks, _MAX_ROWS + 1)).fetchall()
        if len(rows) > _MAX_ROWS:
            return []
        found = {}
        for row in rows:
            document = self.document(row, selected=keys)
            if document and document[0] in keys:
                key, title, body = document
                if key in found:
                    return []
                found[key] = (title, body)
        if any(key not in found for key in keys) or not self._active():
            self.stats['changed'] += 1
            return []
        return [(key, *found[key]) for key in keys]

    def supplement(self, db, query, span, items):
        topic = _topic(query)
        if not topic or not self._active() or span == (0, 0) or 'aired' in dr.categories(query):
            return
        try:
            ids = self._rank(topic, span, self._active)
            rows = self._read(db, ids, span) if ids else []
        except (sqlite3.Error, OSError, ValueError, RuntimeError):
            self.stats['fallback'] += 1
            voice_trace.mark('db_fallback')
            return
        # 原稿を放送済み記事の本文に連結しない。語句で見つかった資料を優先する。
        seen = {x['text'] for _, _, x in items}
        for (slot, _, feature), title, body in rows:
            text = title + '。' + dr.clipped(body, ())
            if text in seen or not dr.safe(text):
                continue
            seen.add(text)
            source = ('準備済み特集原稿' if feature else '準備済み原稿') + '・放送未確認'
            items.append((-1 - len(items), slot, dr.entry(source, text, slot)))
            self.stats['added'] += 1


def attach(store, model_dir, *, view_only=False):
    """開発版で明示的に有効化。準備できない環境では従来の語句検索を続ける。"""
    candidates = getattr(store, 'article_candidates', None)
    owner = getattr(store, 'console_owner', None)
    if candidates is None or not owner or getattr(candidates, 'owner', owner) != owner:
        return False
    try:
        semantic = ArticleSemantic(store, _Encoder(model_dir), view_only=view_only)
        if not semantic.prepare():
            # 権限や世代の確認失敗時には他の資料に切り替えない。
            if not view_only and not semantic.stamp:
                return False
            article_stamp = semantic.stamp
            semantic = PreparedSemantic(store, semantic.encoder, view_only=view_only)
            if not semantic.prepare(article_stamp):
                return False
        candidates.semantic = semantic
        return True
    except Exception:
        logging.getLogger(__name__).warning('ARTICLE_SEMANTIC_UNAVAILABLE')
    return False

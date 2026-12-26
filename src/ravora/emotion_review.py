"""認証済みマイク専用。迷った発話だけを短期保存し、本人の訂正だけで近傍を学習する。"""
import base64
from contextlib import closing, contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
import uuid

import numpy as np

from ravora.database import sqlite_metadata
from ravora.host_ser import CLASSES, PRETRAINED_HEAD_SHA
from ravora.public_privacy import contains_personal_details

LABELS = dict(plain='平常', happy='喜び', surprise='驚き', annoyed='軽い不満', anger='怒り',
              sad='悲しみ', fear='不安・恐れ', disgust='嫌悪', irony='皮肉')
DAY = 86400
MAX_PENDING = 5
DAILY = 3
MAX_LEARNED = 128


def eligible(text):
    from ravora import cohost
    words = cohost.intent_text(text)
    return (len(re.findall('[ぁ-ヿ一-龯々]', words)) >= 2 and not contains_personal_details(text)
            and not cohost.sensitive(text) and not cohost.pushes_back(words)
            and not re.search('オフレコ|忘れて|残さないで|覚えないで|記録しないで|保存しないで|録音しないで|学習しないで', words)
            and not any(rule.search(words) for rule in (
                cohost.STOP, cohost.SOCIAL_LIMIT, cohost.DECLINE, cohost.SERIOUS, cohost.RESUME,
                cohost.REPAIR, cohost.DISLIKE, cohost.PERFORMANCE)))


def personalize(x, pair, examples):
    """v4で同じ二択になった声を照合。近い例で訂正が割れたら使わない。"""
    votes = []
    for label, raw, a, b in examples:
        if label not in LABELS or len(raw) != 1536 * 4 or set(pair) != {a, b}:
            continue
        similarity = float(x @ np.frombuffer(raw, dtype='<f4'))
        if .975 <= similarity <= 1.0001:
            votes.append((similarity, label))
    if not votes:
        return ''
    best, label = max(votes)
    close = [value for score, value in votes if score >= best - .003]
    if len(set(close)) == 1 and (best >= .992 or (label in pair and best >= .98) or len(close) >= 2):
        return label
    return ''


class EmotionReview:
    """会話DB、公開メモリ、録音評価の原本とは別。通常対話と配信の操作権限も分ける。"""
    def __init__(self, state, developer, channel, *, clock=time.time):
        owner = sha256(f'{channel}\0{developer}'.encode()).hexdigest()
        self.path = Path(state) / 'emotion-review' / (owner + '.sqlite3')
        self.clock = clock
        self.busy = threading.BoundedSemaphore(1)
        self.error = False

    @contextmanager
    def database(self):
        root = self.path.parent
        state = root.parent.stat()
        # 開発者コンソールのDynamicUserは毎回変わる。非公開のsetgid stateだけ既存のグループを継承する。
        shared = stat.S_IMODE(state.st_mode) == 0o2770
        try:
            root.mkdir(mode=0o770 if shared else 0o700)
        except FileExistsError:
            pass
        else:
            if shared:
                root.chmod(0o2770)
        info = root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o007 or
                (shared and (state.st_gid != info.st_gid or not info.st_mode & stat.S_ISGID)) or
                (not shared and (info.st_mode & 0o077 or info.st_uid != os.geteuid()))):
            raise OSError('PRIVATE_DIRECTORY_REQUIRED')
        mode = 0o660 if shared else 0o600
        file = sqlite_metadata(self.path, create_mode=mode)
        if (not stat.S_ISREG(file.st_mode) or file.st_nlink != 1 or file.st_mode & 0o007
                or (shared and file.st_gid != state.st_gid) or (not shared and file.st_mode & 0o077)):
            raise OSError('PRIVATE_FILE_REQUIRED')
        if file.st_uid == os.geteuid() and stat.S_IMODE(file.st_mode) != mode:
            os.chmod(self.path, mode, follow_symlinks=False)
        with closing(sqlite3.connect(self.path, timeout=.15)) as db, db:
            db.execute('PRAGMA secure_delete=ON')
            db.execute('''CREATE TABLE IF NOT EXISTS examples (
                id TEXT PRIMARY KEY, created REAL, day INTEGER, model TEXT,
                first TEXT, second TEXT, vector BLOB, caption TEXT, audio BLOB,
                label TEXT, updated REAL)''')
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM examples WHERE label IS NULL AND created <= ?', (self.clock()-7*DAY,))
            yield db

    def _examples(self):
        if not self.path.exists():
            return []
        with self.database() as db:
            return db.execute('SELECT label,vector,first,second FROM examples WHERE label IS NOT NULL AND model=?',
                              (PRETRAINED_HEAD_SHA,)).fetchall()

    def match(self, future, x, p):
        # 読み上げとの混同や分布外の音はレビューにも学習にも使わない。
        i, j = np.argsort(-p)[:2]
        pair = CLASSES[i], CLASSES[j]
        if ('read' in pair or p[i] < .3 or p[j] < .16 or p[i]-p[j] > .45
                or x.shape != (1536,) or not np.isfinite(x).all()):
            return ''
        try:
            learned = personalize(x, pair, self._examples())
            if learned:
                return learned
            future.uncertain = (self, x.astype('<f4').tobytes(), pair)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            self.error = True
        return ''

    def short_reply(self, future, features):
        """朗読等として保留された短い返し。日常の声に架空の二択を付けない。"""
        from ravora.host_acoustics import delivery_point, nearest_delivery
        point = delivery_point(features)
        if point is None or features.pause_ms >= 900:
            return ''
        try:
            examples = [(label, np.frombuffer(raw, dtype='<f4')) for label, raw, _, _ in self._examples()
                        if label in LABELS and len(raw) == 20]
            distances = sorted((np.linalg.norm(v-point), label) for label, v in examples)
            learned = nearest_delivery(point, examples)
            if distances and distances[0][0] <= .20 and len({k for d, k in distances if d <= .70}) == 1:
                learned = distances[0][1]
            if learned:
                return learned
            # 十分な比較例がない間は、出だしや抑揚の変化がある声だけを間引いて残す。
            if (abs(features.onset_pitch_st or 0) >= 1.5 or abs(features.onset_energy_db or 0) >= 3
                    or (features.onset_pause_ms or 0) >= 120 or features.span_st >= 4):
                if not distances or distances[0][0] >= .45:
                    future.uncertain = (self, np.asarray(point, dtype='<f4').tobytes(), ('', ''))
        except (sqlite3.Error, OSError, ValueError, TypeError):
            self.error = True
        return ''

    def played(self, job, caption, audio=None):
        """再生確認後だけ呼ぶ。遅れて完了した解析も同じ発話に限って回収する。"""
        if job is None or job.ser is None or not self.busy.acquire(blocking=False):
            return

        def save():
            try:
                features, _ = job.result(timeout=1)
                if not features or features.voiced_fraction < .5 or features.speech_seconds < .65:
                    return
                if job.ser.result(timeout=1)[1] != 'uncertain':
                    return
                evidence = getattr(job.ser, 'uncertain', None)
                if not evidence or evidence[0] is not self or not eligible(caption):
                    return
                self._offer(caption, audio, *evidence[1:])
            except Exception:
                self.error = True
            finally:
                self.busy.release()

        worker = threading.Thread(target=save, name='ray-emotion-review', daemon=True)
        try:
            worker.start()
        except RuntimeError:
            self.busy.release()
            self.error = True
            return
        return worker

    def _offer(self, text, audio, vector, pair):
        now = self.clock()
        day = int((now + 9*3600) // DAY)
        with self.database() as db:
            # スキップや訂正で当日枠を復活させない。未確認の同一文・同一音声は重ねない。
            if db.execute('SELECT count(*) FROM examples WHERE day=?', (day,)).fetchone()[0] >= DAILY:
                return
            pending = db.execute('SELECT caption,vector FROM examples WHERE label IS NULL AND vector IS NOT NULL').fetchall()
            caption = text[:100]
            if (len(pending) >= MAX_PENDING or any(t == caption or v == vector for t, v in pending)
                    or len(vector) == 20 and any(len(v) == 20 and np.linalg.norm(
                        np.frombuffer(v, dtype='<f4') - np.frombuffer(vector, dtype='<f4')) < .45 for _, v in pending)):
                return
            db.execute('INSERT INTO examples VALUES(?,?,?,?,?,?,?,?,?,NULL,NULL)',
                       (uuid.uuid4().hex, now, day, PRETRAINED_HEAD_SHA, *pair, vector, caption,
                        audio if audio and len(audio) <= 32000*12+44 else None))

    def for_console(self, recognizer, action, key, label):
        data = self.request(action, key, label)
        if action != 'audio':
            data['unavailable'] = (recognizer.status in ('unavailable', 'failed') or
                                   (recognizer.status == 'ready' and not recognizer.pretrained))
        return data

    def request(self, action, key, label):
        """操作画面専用。識別子の使い回しを防ぎ、確定時に音声と原文を破棄する。"""
        if not all(isinstance(v, str) for v in (action, key, label)):
            raise ValueError
        with self.database() as db:
            if action == 'counts' and not key and not label:
                pending, learned = db.execute('''SELECT count(*)-count(label), count(label) FROM examples
                                              WHERE model=? AND vector IS NOT NULL''', (PRETRAINED_HEAD_SHA,)).fetchone()
                return dict(pending_count=pending, learned_count=learned, error=self.error)
            if action == 'audio' and not label:
                row = db.execute('SELECT audio FROM examples WHERE id=? AND label IS NULL', (key,)).fetchone()
                if not row or not row[0]:
                    raise ValueError
                return {'audio': base64.b64encode(row[0]).decode('ascii')}
            if action == 'set' and label in LABELS:
                row = db.execute('''UPDATE examples SET label=?, updated=?, id=?, caption=NULL, audio=NULL
                                    WHERE id=? AND vector IS NOT NULL AND model=?''',
                                 (label, self.clock(), uuid.uuid4().hex, key, PRETRAINED_HEAD_SHA))
                if not row.rowcount:
                    raise ValueError
                db.execute('''DELETE FROM examples WHERE id IN (SELECT id FROM examples
                           WHERE label IS NOT NULL ORDER BY updated DESC LIMIT -1 OFFSET ?)''', (MAX_LEARNED,))
            elif action == 'forget' and not label:
                if not db.execute('''UPDATE examples SET id=?, label=NULL, vector=NULL, audio=NULL,
                                    caption=NULL, first=NULL, second=NULL WHERE id=? AND vector IS NOT NULL''',
                                  (uuid.uuid4().hex, key)).rowcount:
                    raise ValueError
            elif action != 'list' or key or label:
                raise ValueError
            pending = [dict(id=k, time=t, text=caption, pair=[a,b] if a and b else [], audio=bool(wav))
                       for k,t,caption,a,b,wav in db.execute('''SELECT id,created,caption,first,second,audio IS NOT NULL
                       FROM examples WHERE label IS NULL AND vector IS NOT NULL AND model=? ORDER BY created DESC''',
                                                             (PRETRAINED_HEAD_SHA,))]
            learned = [dict(id=k, time=t, label=v) for k,t,v in db.execute('''SELECT id,created,label
                       FROM examples WHERE label IS NOT NULL AND model=? ORDER BY updated DESC''', (PRETRAINED_HEAD_SHA,))]
            return dict(pending=pending, learned=learned, labels=LABELS, error=self.error)

"""Segment the host's live PCM and submit completed utterances off the encoder thread."""
from dataclasses import dataclass
import re
import threading
import time
import uuid

import av
import numpy as np

from ravora.developer_http import RequestError
from ravora.adapters.audio import pcm_wave
from ravora.voice.capture import SpeechOnset
from ravora.live_media import RATE


@dataclass
class Preview:
    """Owned by one uninterrupted silence. Only local recognition may run early."""
    result: dict | None = None
    job: object = None
    decoder: object = None
    elapsed_ms: float = 0.


_CALLOUT_ONLY = re.compile(
    r'^(?:レイ|れい|ねぇ|ねえ|あのさ|あのね|あの|ちょっと|えーと|えっと|あいや|いや|その|じゃあ|まあ|うん|やった|へえ|へぇ|冗談じゃない(?:よ|ね)?)(?:さん|ちゃん)?[、,!！]*$'
)
_TRAILING_INCOMPLETE = re.compile(
    r'(?:[はがをにでともへや、,]|けど|けれど|のに|から|ので|ながら|たり|あいや|いや|ちょっと|レイさん|レイ)$'
)
_LISTEN_SERIOUS = re.compile(r'困って|真剣|マジで|真面目|大事な話|相談|本当に|やめて|いじらない|つらい|辛い|悲し|ショック')
_LISTEN_WARM = re.compile(r'すごい|やった|嬉しい|楽しい|最高|ありがとう|あはは|ははは|笑った|ツッコ|いじって|大好き')
_LISTEN_CONFUSED = re.compile(r'あれ|えっと|なんだっけ|あいや|うーん|迷って|どうしよう')


def sentence_end(text):
    # A call, a setup, an unfinished clause, a refusal/quote-prone phrase, or a change of consent gets the full pause.
    text = text.rstrip('。.!！ ')
    if not text or len(text) < 5 or _CALLOUT_ONLY.fullmatch(text):
        return False
    # Never fast-endpoint on consent changes, setup openers, or short refusal phrases that may be quoted ("『もう冗談はやめて』って...").
    if re.search(r'(?:いじって|からかって|冗談を言って)も?(?:いい|大丈夫)|'
                 r'(?:採点して|測る|計る|増やした|追加した|頑張って|相談したい|聞いてほしい|切り替えて(?:も)?いい|話して(?:も)?いい)(?:ね|よ|な)?[?？]?$|'
                 r'^(?:もう)?(?:冗談|いじ|からか)[^。!?！？]{0,12}(?:やめて|ないで)$', text):
        return False
    if re.search(r'[、,](?:レイ|れい)$', text) and len(text) >= 5:
        return True
    if _TRAILING_INCOMPLETE.search(text):
        return False
    return bool(re.search(r'(?:[?？]|かな|っけ|だろう|[おこごそとどのぼもろよ]う[かよね]|'
                          r'お願い|おねがい|おねだい|(?:何|なん)(?:本|個|枚|人|時|分)だけ|'
                          r'(?:だ|です|ます|でした|くれる|ください|ほしい|欲しい|った|[れしけせめげべね]た|'
                          r'[たるいん]の|ないで|やめて|'
                          r'[しっえめせけれげべね]て|んで|たい|いい|ない|ちゃう|られた|でしょ|じゃん|[てで]るね)(?:ね|よ|な|か|よね)?)$', text))


def host_wave(pcm):
    frame = av.AudioFrame.from_ndarray(np.frombuffer(pcm, dtype='<i2').reshape(1, -1),
                                       format='s16', layout='mono')
    frame.sample_rate = RATE
    # 途中認識ごとにフィルターが循環参照の回収までワーカーを保持するのを防ぐ。
    converter = av.AudioResampler(format='s16', layout='mono', rate=16000, threads=1)
    frames = converter.resample(frame) + converter.resample(None)
    return pcm_wave(b''.join(f.to_ndarray().tobytes() for f in frames), 16000)


def onset_age(detector):
    """末尾の未処理分と発火に必要な連続音を遡る。先読み用の無音は含めない。"""
    history = list(detector.history)
    first = len(history) - detector.voiced
    # 弱い子音を含む連続した立ち上がりも拾う。単発の打音は辿らない。
    if first > 0:
        frames = np.frombuffer(b''.join(history), '<i2').astype(np.float32).reshape(len(history), -1)
        active = np.sum(frames * frames, axis=1) >= detector.frame_power_threshold * 10**(-.6)
        while first and active[first-1]:
            first -= 1
    if first < 2:  # 再生中の入力抑制などで冒頭が欠けている可能性がある
        return None
    return ((len(history) - first) * detector.frame_bytes + len(detector.pending)) / (2 * RATE)


class LiveHandsfree:
    def __init__(self, submit, max_seconds, onset_dbfs, silence_ms, *, language='auto'):
        self.submit = submit
        self.max_bytes = max_seconds * RATE * 2
        self.onset_dbfs = onset_dbfs
        self.quiet_power = (32768 * 10 ** ((onset_dbfs - 4) / 20)) ** 2
        self.cohost_endpoint = False
        self.preview = self.preview_request = None
        self.preview_busy = False
        self.end_bytes = silence_ms * RATE * 2 // 1000
        self.condition = threading.Condition()
        self.language = language
        self.cancel = self.worker = self.pending = self.utterance = None
        self.closed = self.processing = False
        self.playback_until = 0
        self.ray_signal = self.ray_end = self.packet_at = None
        self.listen_during_playback = False
        self.result = ''
        self._listen_cue = ''
        self._listen_baseline_db = -24.0
        self._listen_db_samples = []
        self._listen_surprise_until = 0.0
        self._listen_pause_count = 0

    def _arm(self, wait_for_quiet=False):
        self.onset = SpeechOnset(self.onset_dbfs, sample_rate=RATE, wait_for_quiet=wait_for_quiet)
        self.utterance = None
        self.ray_signal = self.ray_end = self.reply_gap_ms = self.packet_at = None
        self.quiet_bytes = 0
        self.hesitated = False
        self.clean_bytes = 0
        self.weak_frame = False
        self.preview_request = self.candidate = None
        self.attempts = 0
        self._listen_cue = ''
        self._listen_pause_count = 0
        self._listen_surprise_until = 0.0

    def session(self, enabled, *, listen_during_playback=False):
        with self.condition:
            if self.cancel:
                self.cancel.set()
            self.cancel = threading.Event() if enabled and not self.closed else None
            self.listen_during_playback = self.cancel is not None and listen_during_playback
            if self.listen_during_playback:
                self.playback_until = 0
            self.pending = None
            self.processing = False
            self.result = ''
            self._arm()
            if self.cancel and self.worker is None:
                self.worker = threading.Thread(target=self._run, name='ray-host-stt', daemon=True)
                self.worker.start()

    def playback(self):
        with self.condition:
            if self.listen_during_playback:
                return
            now = time.monotonic()
            if self.cancel and now >= self.playback_until:
                self._arm()
            self.playback_until = now + .3

    def encoded_ray(self, turn, end):
        """Keep only a provisional reference while the same microphone session is open."""
        with self.condition:
            self.ray_end = None
            self.ray_signal = (turn, end) if self.cancel and self.utterance is None else None

    def played_ray(self, turn):
        with self.condition:
            if self.ray_signal and self.ray_signal[0] == turn:
                self.ray_end = self.ray_signal[1]
                self.ray_signal = None

    def feed(self, pcm, *, gap=False):
        with self.condition:
            now = time.monotonic()
            if self.cancel is None:
                return
            if gap:
                self._arm()
            if now < self.playback_until:
                return
            if self.utterance is None:
                # 並べ直されたパケットや入力停止を相手の「間」として解釈しない。
                if self.packet_at is not None and abs(now - self.packet_at - len(pcm)/(2*RATE)) > .12:
                    self.ray_signal = self.ray_end = None
                self.packet_at = now
                onset = self.onset.feed(pcm)
                if onset is not None:
                    if self.ray_end is not None:
                        age = onset_age(self.onset)
                        if age is not None and 0 <= (delay := now - age - self.ray_end) <= 4:
                            self.reply_gap_ms = round(delay * 1000)
                    self.ray_signal = self.ray_end = None
                    self.utterance = bytearray(onset)
                    self.utterance_language = self.language
                    self.adaptive = self.cohost_endpoint and self.language == 'ja'
                return
            self.utterance.extend(pcm)
            samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32)
            # Dell packets are 100 ms. Inspect the tail at onset resolution, but never
            # submit from inside a packet whose later frames may contain more speech.
            size = RATE // 50 if self.adaptive and self.preview else len(samples)
            for pos in range(0, len(samples), size):
                block = samples[pos:pos+size]
                power = np.mean(block * block)
                if power >= self.quiet_power and self.quiet_bytes >= RATE * 2 * .24:
                    self.hesitated = True
                    self._listen_pause_count += 1
                self.quiet_bytes = self.quiet_bytes + 2*len(block) if power < self.quiet_power else 0
                # 無音中に20msだけ雑音が増えたときは、次のフレームまで終端判定を保留する。
                # 発声閾値以上の音や、続く弱い音は即座に先読みを無効化する。
                if (self.adaptive and self.preview and self.clean_bytes >= .1 * RATE * 2
                        and self.quiet_power * .5 <= power < self.quiet_power and not self.weak_frame):
                    self.weak_frame = True
                    continue
                self.weak_frame = False
                self.clean_bytes = self.clean_bytes + 2*len(block) if power < self.quiet_power * .5 else 0
                if not self.clean_bytes:
                    self.candidate = self.preview_request = None
            # Provisional real-time listening cue (never persisted, superseded by formal JEV after end-of-speech).
            self._update_listening_cue(samples)
            self.speech_end = time.monotonic() - self.quiet_bytes / (2 * RATE)
            voiced_bytes = len(self.utterance) - self.quiet_bytes
            long_enough = voiced_bytes >= RATE * 2 * 1.1
            preview_ready = voiced_bytes >= RATE * 2 * .55
            clean = self.clean_bytes / (RATE * 2)
            # 長い独話では、序盤の息継ぎで先読みの枠を使い切らない。ローカルのみ。
            seconds = voiced_bytes / (2 * RATE)
            limit = min(6, 3 + int(seconds // 6))
            preview_delay = .20 if self.attempts >= 2 or seconds >= 5 else .08
            if (self.adaptive and self.preview and not self.weak_frame and preview_ready and clean >= preview_delay
                    and self.candidate is None and self.attempts < limit
                    and not (self.processing or self.pending or self.preview_busy)):
                self.attempts += 1
                self.candidate = Preview()
                # Stabilize the RMS noise estimate without waiting for additional silence.
                pad = max(0, int(.4 * RATE * 2) - self.clean_bytes)
                self.preview_request = (self.cancel, self.candidate, bytes(self.utterance), pad)
                self.condition.notify()
            early = self.adaptive and not self.preview and long_enough and not self.hesitated and clean >= .4
            if self.candidate:
                early = self._complete()
            full = len(self.utterance) >= self.max_bytes
            if full or early or self.quiet_bytes >= self._end_bytes():
                self._finish(full)

    def _end_bytes(self):
        # 機材への禁止と本人への拒否が並ぶ時、前半だけで同意を判定しない。
        if self.candidate and self.candidate.result:
            text = self.candidate.result['text'].rstrip('。.!！ ')
            if re.fullmatch(r'[^。!?！？]{1,36}(?:触ら|いじら)ないで(?:ね)?', text):
                from ravora.cohost import OBJECT
                if OBJECT.search(text):
                    return max(self.end_bytes, 1050 * RATE * 2 // 1000)
        return self.end_bytes

    def _update_listening_cue(self, samples):
        now = time.monotonic()
        rms = float(np.sqrt(np.mean(samples * samples))) / 32768.0
        db = 20.0 * float(np.log10(max(rms, 1e-6)))
        if db > self.onset_dbfs:
            self._listen_db_samples.append(db)
            if len(self._listen_db_samples) > 40:
                self._listen_db_samples.pop(0)
            if len(self._listen_db_samples) >= 8:
                self._listen_baseline_db = float(np.median(self._listen_db_samples[:-2]))
        preview_text = self.candidate.result['text'] if (self.candidate and self.candidate.result) else ''
        if preview_text:
            if _LISTEN_SERIOUS.search(preview_text):
                self._listen_cue = 'listening_serious'
                return
            if _LISTEN_CONFUSED.search(preview_text):
                self._listen_cue = 'listening_confused'
                return
            if _LISTEN_WARM.search(preview_text):
                self._listen_cue = 'listening_warm'
                return
        if db >= self._listen_baseline_db + 8.5 and db >= -16.5:
            self._listen_surprise_until = now + 0.65
            self._listen_cue = 'listening_surprise'
            return
        if now < self._listen_surprise_until:
            self._listen_cue = 'listening_surprise'
            return
        if self.quiet_bytes >= int(0.55 * RATE * 2):
            self._listen_cue = 'listening_tilt'
            return
        if self._listen_pause_count >= 2:
            self._listen_cue = 'listening_confused'
            return
        if db >= self._listen_baseline_db + 3.0 and db > -22.0 and len(self.utterance) >= RATE * 2 * 0.7:
            self._listen_cue = 'listening_warm'
        elif db <= self._listen_baseline_db - 4.5 and db > self.onset_dbfs - 4 and len(self.utterance) >= RATE * 2 * 0.8:
            self._listen_cue = 'listening_serious'

    def listening_cue(self):
        with self.condition:
            return self._listen_cue if self.utterance is not None else ''

    def _complete(self):
        if self.weak_frame or not (self.candidate and self.candidate.result):
            return False
        raw = self.candidate.result['text']
        if self._end_bytes() > self.end_bytes:
            return False
        # 長い説明中の質問調の区切りにも、次の文が続くのを待つ。
        if (self.utterance and len(self.utterance)-self.quiet_bytes >= 5 * RATE * 2
                and self.clean_bytes < .66 * RATE * 2):
            return False
        # 一息で述べた前置きの後に依頼が続くことがある。話し直し済みなら通常の短縮を使う。
        if not self.hesitated and re.search(r'たよ[。 ]*$', raw):
            return False
        # 明示的な取り消しの末尾まで届いたら、再許可断片専用の待ち時間は不要。
        if re.search(r'(?:言ってない|言っていない|取り消す|撤回する)(?:ね|よ)?[。.!！ ]*$', raw):
            return self.clean_bytes >= .40 * RATE * 2
        if re.search(r'(?:ここまでにしよう|この辺にしよう|やめにしよう)(?:ね|よ)?[。.!！ ]*$', raw):
            return self.clean_bytes >= .46 * RATE * 2
        if sentence_end(raw):
            need = .36 if self.hesitated else .30
            # 過去形の報告・話題導入には続く依頼があり得る。質問の短い終端は維持。
            if re.search(r'(?:た|話だ|話です)(?:ね|よ|な)?[。.!！ ]*$', raw):
                need = .46
            return self.clean_bytes >= need * RATE * 2
        txt = raw.rstrip('。.!！ ')
        if (len(txt) >= 5 and not _CALLOUT_ONLY.fullmatch(txt)
                and not _TRAILING_INCOMPLETE.search(txt)
                and not re.search(r'(?:いじって|からかって|冗談を言って)も?(?:いい|大丈夫)|(?:やめて|ないで|切り替えて(?:も)?いい)[?？]?$', txt)):
            need = .64 if self.hesitated else .58
            return self.clean_bytes >= need * RATE * 2
        return False

    def _finish(self, full):
        if self.pending is None:
            end = self.speech_end if self.adaptive and not full else None
            candidate = self.candidate if end is not None else None
            self.pending = (self.cancel, bytes(self.utterance[:self.max_bytes]), self.utterance_language,
                            end, candidate, self.reply_gap_ms if not full else None)
            self.condition.notify()
        else:
            self.result = 'HOST_MIC_BUSY'
        self._arm(wait_for_quiet=full)

    def speaking(self):
        with self.condition:
            return self.utterance is not None

    def _run(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.closed or self.pending or self.preview_request)
                if self.closed:
                    return
                preview = self.preview_request
                if preview:
                    cancel, candidate, pcm, pad = preview
                    self.preview_request = None
                    self.preview_busy = True
                else:
                    cancel, pcm, language, end, candidate, reply_gap_ms = self.pending
                    self.pending = None
                    self.processing = True
            if preview:
                try:
                    if not cancel.is_set():
                        self.preview(candidate, host_wave(pcm + bytes(pad)), cancel)
                except Exception:
                    # The completed packet will still pass the ordinary recognition gates.
                    candidate.result = None
                finally:
                    with self.condition:
                        self.preview_busy = False
                        if self.candidate is candidate and self._complete():
                            self._finish(False)
                continue
            try:
                options = {'speech_end': end} if end is not None else {}
                if reply_gap_ms is not None:
                    options['reply_gap_ms'] = reply_gap_ms
                if candidate and candidate.result:
                    options['preview'] = candidate
                self.submit(uuid.uuid4().hex, host_wave(pcm), already_aired=True, cancel=cancel, language=language, **options)
                code = 'received'
            except RequestError as exc:
                code = exc.code
            except Exception:
                code = 'HOST_RECOGNITION_FAILED'
            with self.condition:
                if self.cancel is cancel:
                    self.processing = False
                    self.result = code
                    self.condition.notify_all()

    def status(self):
        with self.condition:
            if self.utterance is not None:
                state = 'speaking'
            elif self.processing or self.pending:
                state = 'transcribing'
            elif self.cancel and time.monotonic() < self.playback_until:
                state = 'playback'
            else:
                state = 'listening' if self.cancel else 'off'
            return {'state': state, 'result': self.result}

    def close(self):
        with self.condition:
            self.closed = True
            self.session(False)
            self.condition.notify_all()
        if self.worker:
            self.worker.join()

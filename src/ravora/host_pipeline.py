"""連続発話の区切りと仮の読み上げ。既存のセッションから同じ先行生成を呼び出せる。"""

from ravora.host_reply import HostReply
from ravora.ray_character import PublicDecoder
from ravora.voice.capture import PhrasePause as PhrasePause, StreamingTranscript as StreamingTranscript
from ravora.voice.draft import VoiceLead as VoiceLead
from ravora.voice.intent import asks_for_reply as asks_for_reply
from ravora.voice.intent import completed_alternative as completed_alternative
from ravora.voice.intent import continuation_request as continuation_request
from ravora.voice.intent import explained_example as explained_example
from ravora.voice.intent import resumed_conclusion as resumed_conclusion
from ravora.voice.intent import named_work_question as named_work_question
from ravora.voice.intent import turn_cue as turn_cue


class PrivateSpeech:
    """プレビューは合成専用。受信完了後に同一本文・演技・出力形式を再検査する。"""

    def __init__(self, estimate, limit, *, kanon=False, source='', local_preview=False, classify=True):
        self.local_preview = local_preview
        self.reply = HostReply(estimate, limit, kanon=kanon, focus=True, source=source, classify=classify)
        self.decoder = PublicDecoder(structured=True, expand_wire=self.reply.expand, limit=limit)
        self.final = None

    def feed(self, delta):
        self.decoder.feed(delta)
        if self.reply.kanon or self.local_preview:
            return self.reply.closed_speech(self.decoder.raw)
        preview = self.reply.preview_output(self.decoder.raw)
        return preview.speech if preview else None

    def finish(self):
        (self.final,) = self.decoder.feed('', final=True)
        return self.final


def owner_style(response, acting, *, contour=False):
    """音声送出までに完了した同一発話の推定だけを使い、話者の推定値を記録しない。"""
    session = response.session
    pending = getattr(session, 'owner_ser_input', None)
    if (not pending or pending[0] != response.key or session.key != response.key
            or response.typed or response.language != 'ja-JP' or not session.session_memory
            or not response.developer_speaker or response.viewer != session.store.console_owner
            or response.metrics.get('private_input_held') or response.metrics.get('private_viewer_masked')
            or response.metrics.get('invalid_draft_local_reply')):
        return ''
    from ravora.emotion_review import eligible
    from ravora.host_delivery import owner_voice_style
    if (not eligible(response.text)
            or any(word in response.text for word in ('話し方', '声色', '口調', '演技', '読み上げ'))):
        return ''
    features, status = session.store.owner_ser.collect(pending[1])
    state = status.get('ser_status', status['status'])
    response.metrics['local_ser_status'] = state
    if 'ser_ms' in status:
        response.metrics['local_ser_ms'] = status['ser_ms']
    if contour and features and status.get('ser_status') == 'uncertain':
        from ravora.host_acoustics import relative_opening
        return relative_opening(features, acting)
    if not features or status.get('ser_status') != 'ready':
        return ''
    return owner_voice_style(features.expression, acting)

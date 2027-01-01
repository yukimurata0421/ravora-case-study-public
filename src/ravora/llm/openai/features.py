"""日本語特集の本文作成だけをLuna Fastへ。公開資料以外の入力経路を持たない。"""
from dataclasses import replace
import uuid

from ravora import ray_speech
from ravora.article_reading import EditionHeld
from ravora.conversation import MemoryStore
from ravora.luna_news import LunaBank, NewsModel
from ravora.luna_transport import WebSocket
from ravora.openai_voice import load_key
from ravora.adapters.errors import ProviderError


class FeatureBank(LunaBank):
    def __init__(self, store, window, *, history=None, judge=None):
        super().__init__(store, window, perspective_judge=judge, learn_failures=judge is not None)
        self.history = history

    def rejection_handler(self, article):
        if self.readonly or not self.learn_failures:
            return None
        return lambda item, reason: ray_speech.rejected(self.history, self.slot, article, item, reason)


def account(path, *, readonly):
    from ravora.luna_brief import brief
    store = MemoryStore.existing(path, readonly=readonly)
    store.scheduled_budget = store.luna_only = True
    store.news_encoder = brief
    return store


def connection(store, policy, slot, current):
    return NewsModel(store, slot, policy.limits, WebSocket(load_key(policy.key_file)),
                     allow_article_text=True, current=current)


def writer(model, settings):
    store, slot = model.store, model.slot
    local = replace(settings, comment_source='twitch', language='ja-JP')

    def ask(purpose, prompt, data, schema, tokens, temperature):
        if purpose not in ('ja_deep_plan', 'ja_deep_write', 'ja_deep_review', 'ja_deep_sequence'):
            raise ProviderError('NOT_FEATURE_SCRIPT')
        turn = uuid.uuid4().hex
        store.start(turn, 'series-preparation:ja', '', usage_session=f'ja-news-prep-{slot}')
        try:
            answer = model.inquire(store, local, turn, purpose, prompt, data, schema,
                                   tokens, news_prep_slot=slot)
        except Exception:
            store.finish(turn, '', 'held', dict(purpose=purpose))
            raise
        store.finish(turn, '', 'prepared', dict(purpose=purpose))
        return answer
    return ask


def chapters(bank, article, ask):
    from ravora.japanese_news_desk import paragraphs
    material = tuple(paragraphs(article, ask, bank))
    lines = [line for chapter in material for line in chapter]
    if (len(material) < 3 or not any(l.check.startswith('ja-news/report/what-') for l in lines)
            or sum(l.check.startswith('ja-news/view/ray-') for l in lines) < 2):
        raise EditionHeld(article)
    return material, lines

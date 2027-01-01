"""同じ送信・予算・完了記録を日本語配信と比較試験で使う。自動再送はしない。"""
from contextlib import aclosing
import json
import time

from ravora import luna_budget
from ravora.openai_voice import ResponseError
from ravora.adapters.errors import ProviderError


async def request(store, api, limits, turn, stage, wire, *, check, info=None, settle=False, current=None,
                  news=None):
    profile = news.profile if news is not None else luna_budget.PROFILES[stage]
    summary = dict(purpose=stage, service_tier=profile.tier, effort=profile.effort, route='ws')
    if news is not None:
        if news.purpose != stage or news.wire != wire or news.turn != turn:
            raise ProviderError('INVALID_LUNA_NEWS_SOURCE')
        summary.update(news.metadata())
    if info is None:
        info = {}
    stats = info['usage'] = {}
    key = info['id'] = store.prepare_call(
        turn, 'openai', 'stream_generate',
        summary,
        model=profile.model, mode='cloud')
    sent = None

    def before_send(size, output, attempts):
        nonlocal sent
        if sent is not None or not len(wire) <= size <= len(wire)+64:
            raise ResponseError('LUNA_REPEATED_OR_CHANGED')
        info['reserved'] = luna_budget.reserve(store,key,size,output,attempts,limits,check=check,news=news)
        sent = time.monotonic()

    parts = []
    try:
        async with aclosing(api.generate(wire,profile,stats,before_send)) as stream:
            async for part in stream:
                if not parts:
                    info['first_ms'] = (time.monotonic()-sent)*1000
                parts.append(part)
        info['full_ms'] = (time.monotonic()-sent)*1000
        store.call_usage(key,stats)
        store.call_state(key,'response_received')
        if not parts:
            raise ResponseError('LUNA_EMPTY')
        result = news.parse(''.join(parts)) if news is not None else json.loads(''.join(parts))
        if not isinstance(result,dict):
            raise ResponseError('LUNA_OUTPUT_SHAPE')
        if current is not None and not current():
            raise ResponseError('LUNA_CANCELLED')
        if news is not None:
            from ravora.luna_news import answer_hash
            luna_budget.accept(store,key,stats,settle=settle,news_answer=answer_hash(result))
        else:
            luna_budget.accept(store,key,stats,settle=settle)
        return result
    except BaseException as error:
        # 例外本文には応答・接続先等が含まれ得る。台帳には分類だけを残す。
        code = str(error) if isinstance(error,ResponseError) else type(error).__name__
        if isinstance(error, ProviderError) and str(error) in luna_budget.LIMITS | {
            'LUNA_SOURCE_UNAVAILABLE', 'INVALID_LUNA_LEDGER', 'INVALID_LUNA_RESERVATION', 'DUPLICATE_LUNA_DISPATCH',
            'LUNA_USAGE_UNCONFIRMED', 'LUNA_USAGE_MISMATCH', 'JA_NEWS_PREP_SHORT_LIMIT',
            'JA_NEWS_PREP_SLOT_LIMIT', 'INVALID_LUNA_NEWS_SOURCE'
        }:
            code = str(error)
        info['failure'] = code
        if stats.get('total_tokens') is not None:
            store.call_usage(key,stats)
        state = ('cancelled_before_send' if sent is None else
                 'failed' if stats.get('total_tokens') else 'outcome_unknown')
        store.call_state(key,state,code=code)
        raise

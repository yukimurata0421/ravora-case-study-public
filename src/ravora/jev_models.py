"""配信で検証対象にする固定モデルと通常エンドポイントの入力単価。"""
from datetime import datetime, timezone

BASELINE = 'jev-1.14.0'
LTS = 'jev-1.16.0'
SCHEDULED_MODELS = (BASELINE, LTS)
# https://docs.typesafe.ai/models — 100万入力トークン当たりのミリドル。
STANDARD_RATE = 42
INTRO_RATE = 21
INTRO_END = int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp())


def input_rate(model, created_at, response_model=None):
    if (model == LTS and response_model in (None, LTS)
            and created_at is not None and created_at < INTRO_END):
        return INTRO_RATE
    return STANDARD_RATE

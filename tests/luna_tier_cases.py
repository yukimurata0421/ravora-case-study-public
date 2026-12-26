"""Synthetic board inputs used by the offline wire tests."""
from dataclasses import dataclass
import re
import json
from ravora.conversation import reply_reservation
from ravora.desk_decision import Cue, Decision
from ravora.providers import compact_inquiry_body

LIMIT = 1200

def require(condition, code):
    if not condition:
        raise ValueError(code)

@dataclass(frozen=True)
class Example:
    index: int
    cue: Cue
    aired: Decision
    report: dict
    calls: tuple
    lead_seconds: float
    first_write: float
    opened: float

    @property
    def key(self):
        return f'T{self.index:03d}'

    def initial(self):
        prompt, data, shape = self.cue.request()
        require(self.cue.kind == 'tier' and not any((self.cue.comment, self.cue.owner, self.cue.origin))
                and set(data)-{'detail'} == {'action','item','theme','criterion','placed','hint','allowed',
                'recent','opening','reference_rank','ask_listener','body_chars','avoid'}, 'UNEXPECTED_INPUT')
        # 発言履歴は配信した前3品の言い出しだけ。個人情報やリンクを追加しない。
        require(len(data['recent']) <= 3 and all(len(x['remark']) <= 18 and x['item'] in data['placed']
                for x in data['recent']), 'RECENT_MISMATCH')
        require(not re.search(r'@|https?://|[0-9０-９]{7}|sk-[\w-]{10,}', json.dumps(data,ensure_ascii=False)),
                'UNEXPECTED_CONTENT')
        return prompt, data, shape

    def reservation_matches(self):
        body = compact_inquiry_body(*self.initial(), LIMIT, .65)
        return reply_reservation(len(body), LIMIT) == self.calls[0]['reserved']

"""Shared cues for a question, hesitation or an unfinished sentence."""

import re

_INVITE = re.compile(
    r'(?:ください|くれる|もらえる|お願い|聞かせて|教えて|どう思う|どうかな|'
    r'できますか|てほしい|て欲しい|どうですか|どうする|いいですか)(?:よ|ね|かな)?[。！!？?]?$'
)
_THINKING = re.compile(r'(?:っけ|だろう|かな|よね|というか|待って(?:よ|ね)?|なくてもいい)[。？?…]*$')
_CONTINUING = re.compile(
    r'(?:えー*っ?と|あの[ーね]?|うーん|その|つまり|けど|だけど|'
    r'途中|から|ので|とか|例えば|それで|待って(?:ね|よ)?|[をがはもとに、,])[。！!…]*$'
)

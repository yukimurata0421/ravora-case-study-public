"""日本語のレイ向けの文末指標。人物の属性を推定するものではない。"""
import re


# 「読んだ。」「選んだ。」は動作。「いいんだ。」「〜なのだ。」とは区別する。
PAST = re.compile(r'(?:読|飲|呼|遊|飛|選|運|転|喜|学|並|跳|結|及|浮か|頼|好|'
                  r'踏|積|住|休|進|沈|澄|済|噛|編|包|望|悩|掴|挟|摘|組|含|縮|'
                  r'込|楽し|つま|はさ|つか|たの|えら|の|よみこ|まな)んだ$')
BLUNT = re.compile(r'(?:だ|である|だぞ|だぜ|だろ(?:う)?|じゃねえ|なのさ|であろう|だな[あぁ]*)$')
FEMININE = re.compile(r'(?:かしら(?:ね)?|なの(?:よね|ね|よ)?|(?<![もモ])の(?:よね|ね|よ)?|'
                       r'わ(?:よね|ね|よ)|[いなうくすむるただ]わ)$')
POLITE = re.compile(r'(?:です|でした|でしょ(?:う)?|ます|ました|ません(?:でした)?|ましょう|'
                    r'ございます|ください)(?:か|ね|よね|よ)?$')


def register(text):
    """原稿全体で強い断定を優先。中立の「だね」「だよ」は単独では加点しない。"""
    endings = [s.rstrip(' \n\r\t…っ〜～ー」』”）') for s in re.split(r'[。！!？?\n]+', text)]
    if any(BLUNT.search(s) and not PAST.search(s) for s in endings):
        return 'blunt'
    if any(FEMININE.search(s) for s in endings):
        return 'feminine'
    if any(POLITE.search(s) for s in endings):
        return 'polite'
    return 'neutral'

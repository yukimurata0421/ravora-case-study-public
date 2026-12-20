"""日本語の会話用。演技はレイの返答の意図を使い、話者の表出とは分ける。"""
import re

# Irodori v5 の声質は発話と演技から分離する。指定文をそのままモデルに渡す。
VOICE_CAPTION = 'ヒロイン女性16歳、若くて高め、女友達、おっとり、落ち着きのある'

# モデルをロードするプロセスで定数のままキャッシュできるようにする。
CAPTIONS = {
    'normal': '友達との自然な会話。力を抜き、明瞭に短く答える。',
    'proud': '少し得意げに、言葉の最後に軽く自信を込める。',
    'ironic': '友達への軽いツッコミ。少し笑いを含ませ、さらっと言う。',
    'delighted': '発見を分かち合うように明るく、弾む声で話す。',
    'surprised': '一瞬驚き、すぐに普段の落ち着いた話し方に戻る。',
    'warm': 'そばにいる友達にゆっくり優しく、自然な声で語りかける。',
    'serious': '相手をまっすぐ見て、静かに、語尾まで明瞭に言い切る。',
    'amused': '笑みを浮かべて、軽やかな会話のテンポで返す。',
    'weary': '少し呆れながらも親しげに、語尾は軽く下げる。',
    'worried': '相手を気遣い、柔らかく穏やかな声で、はっきりと答える。',
}
_COUNT = re.compile(r'(?<![\d.．])([1-9１-９])つ(?![きくけこか])')
_READ = ('ひとつ', 'ふたつ', 'みっつ', 'よっつ', 'いつつ', 'むっつ', 'ななつ', 'やっつ', 'ここのつ')


def spoken_line(text):
    """読みだけを直す。表示用・記憶用の本文には適用しない。"""
    line = _COUNT.sub(lambda m: _READ[int(m[1])-1], text)
    if not line.endswith(tuple('。、！？!?…」』）')):
        line += '。'
    return line if len(line) <= 130 else text


# 追加の演技候補。元の声・テンポを再現する既定値とは別に選択する。
_RELAXED = {
    'normal': '穏やかな普段の会話。',
    'proud': '少し得意げに。',
    'ironic': '冗談っぽく、軽く。',
    'delighted': '嬉しそうに、やわらかく微笑んで。',
    'surprised': 'ちょっと驚いて。',
    'warm': '親しげに優しく。',
    'serious': '落ち着いて、まっすぐに。',
    'amused': '楽しそうに、少し笑いながら。',
    'weary': '呆れ気味に。',
    'worried': '気遣うようにやさしく。',
}


# 高音質版の合成参照は補正前の高さで符号化し、発話時にのみ高さを変える。
# 歌や話者本人の録音、台詞自体はプリセットに含めない。
_STUDIO = {
    'normal': (CAPTIONS['normal'], 0, 1.015),
    'proud': ('親しげな日常の会話。軽く声を弾ませて尋ねる。', 207, 1.01),
    'ironic': ('笑いをこらえた軽いツッコミ。さらっと、最後だけ相手に問いかける。', 0, 1.0),
    'delighted': ('思わず声が弾む。笑顔で、やわらかく親しげに話す。', 42, 1.025),
    'surprised': (CAPTIONS['surprised'], 8, 1.025),
    'warm': ('相手のそばで穏やかに。最後の母音をやさしくほどく。', 207, 1.045),
    'serious': ('真剣に落ち着いて、相手を責めずに、言葉をはっきり。', 0, 1.0),
    'amused': ('笑みを浮かべて、やわらかく親しげに話す。', 8, 1.025),
    'weary': ('友達に本音を伝える。ゆっくり息を抜いて、最後は静かに言い切る。', 0, 1.035),
    'worried': (CAPTIONS['worried'], 207, 1.045),
}


def studio_pitch(acting):
    """演技が落ち着いた場面は、合成参照の中音をそのまま残す。単位は半音。"""
    if acting not in _STUDIO:
        raise KeyError(acting)
    return 0.0 if acting in ('warm', 'serious', 'weary', 'worried') else 1.05


def synthesis_options(text, acting='normal', *, preset='default', reference_latent=None):
    """Irodori v5 Small PDD 2step 用。参照時は事前に符号化した音声のパスを指定する。"""
    if preset == 'default':
        caption = CAPTIONS[acting]
        seed, scale = 0, 1.0
    elif preset == 'relaxed':
        caption = _RELAXED[acting] + ' 一息で話し、語尾は自然に抜く。'
        seed, scale = 42, 1.035
    elif preset == 'studio':
        if reference_latent is None:
            raise ValueError('Irodori studio requires a pinned reference')
        caption, seed, scale = _STUDIO[acting]
    else:
        raise ValueError('Unknown Irodori preset')
    # v5 の話者指定は排他的。参照指定の不備で別の声に切り替えない。
    if reference_latent is None:
        speaker = dict(voice_caption=VOICE_CAPTION)
    elif isinstance(reference_latent, str) and reference_latent.strip():
        speaker = dict(ref_latent=reference_latent)
    else:
        raise ValueError('Expected a non-empty Irodori reference latent path')
    return dict(text=spoken_line(text), **speaker, style_caption=caption,
                seed=seed, num_steps=2, duration_scale=scale)

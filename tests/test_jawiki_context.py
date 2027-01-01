"""同じ会話での百科事典の検索と、読み上げ直前の根拠検査。外部の通信は行わない。"""
import unittest
from unittest.mock import patch

from ravora import jawiki
from ravora.developer_reference import RECENT_EXCHANGE

BOOK = '白銀物語'
NAME = 'ミクル'
QUESTION = f'{BOOK}の{NAME}って知ってる？'
LOOKUP = f'{BOOK}{NAME}でウィキペディアで調べたら出てくんじゃないの？'


def exchange(question, answer='そうなのね。', **kwargs):
    return dict(source=RECENT_EXCHANGE, text=f'本人「{question}」 レイ「{answer}」', **kwargs)


class Subject(unittest.TestCase):
    def test_geography_after_an_explicit_switch_uses_only_the_current_question(self):
        q = 'カナダの首都を一言で教えてください。'
        for opening in ('話を変えます。', '話題を変えて、'):
            text = opening + ' ' + q
            self.assertEqual(jawiki.request_key(text), ('カナダ', ('首都',)))
            self.assertEqual(jawiki.target(text, q, 'B3'), q)
            self.assertEqual(jawiki.target(text, q, 'B2'), '')
        for opening in ('話を変えないで。', '話を変えます。調べないで。', '話を変えます。先に別の質問。'):
            self.assertFalse(jawiki.target(opening + ' ' + q, q, 'B3'))
            self.assertFalse(jawiki.place_fact(opening + ' ' + q))

    def test_geographical_question_separates_place_from_requested_attribute(self):
        for question, place, cue in (
            ('アイスランドの首都を一言で教えて。', 'アイスランド', '首都'),
            ('ブラジルの首都の名前を教えてください。', 'ブラジル', '首都'),
            ('スペインの首都の名前を教えてもらえる？', 'スペイン', '首都'),
            ('ブラジルの首都の名前って何？', 'ブラジル', '首都'),
            ('ウィキペディアでギリシャの首都を調べて教えて。', 'ギリシャ', '首都'),
            ('ブラジルの首都はどこか知ってる？', 'ブラジル', '首都'),
            ('ポルトガルの首都を一言で答えてほしいな。', 'ポルトガル', '首都'),
            ('群馬県の県庁所在地を答えてもらえますか。', '群馬県', '県庁所在地'),
            ('岩手県の県庁所在地の名称は何ですか。', '岩手県', '県庁所在地'),
            ('群馬県の県庁所在地はどこですか？', '群馬県', '県庁所在地'),
            ('スイスの公用語は何ですか。', 'スイス', '公用語'),
            ('ウィキペディアで、大阪府の府庁所在地を教えて。', '大阪府', '府庁所在地'),
        ):
            self.assertEqual(jawiki.request_key(question), (place, (cue,)), question)
        for question in ('以前の首都を教えて。', '私の住所の県庁所在地はどこ？',
                         '日本の首都を一言で教えて。いや訂正、やめて。', 'レイの首都はどこ？',
                         '旧王国の首都の名前を教えて。', 'フランスと日本の首都の名前を教えて。',
                         '前回のニュースの首都ってどこ？', '英語の公用語を教えてもらえるなら歴史も。'):
            self.assertIsNone(jawiki.place_fact(question), question)

    def test_timeline_dispute_with_a_role_keeps_only_the_named_subject(self):
        subject = BOOK + 'の' + NAME
        explicit = 'そうだよね。結局ミクルは災害の時に王子の家庭教師だったんだよね。'
        correction = 'そうじゃなくて、災害の時はもう王子の家庭教師をしてなかった？'
        self.assertEqual(jawiki.request_key(explicit, [exchange(QUESTION)]),
                         (subject, ('災害', '家庭教師')))
        self.assertEqual(jawiki.request_key(correction, [exchange(QUESTION), exchange(explicit)]),
                         (subject, ('災害', '家庭教師')))
        self.assertIsNone(jawiki.request_key(correction))
        for phrase in ('そうじゃなくて、音楽の話だよ。', '違う。北海道のこと。',
                       'そうじゃなくて、災害の時の教師の住所を調べて。',
                       'そうじゃなくて、事故の時の家庭教師の話はやめて。',
                       'そうじゃなくて、別の災害の時の家庭教師を調べて。'):
            self.assertIsNone(jawiki.request_key(phrase,[exchange(QUESTION)]), phrase)
        for prior in (exchange(QUESTION, interrupted=True), exchange('別の話にして。')):
            self.assertIsNone(jawiki.request_key(correction, [exchange(QUESTION),prior]))

    def test_certainty_in_one_clause_is_not_cancelled_by_an_unrelated_disclaimer(self):
        from ravora.wiki_evidence import verify
        key = (BOOK + NAME, ('人気',))
        article = dict(title=BOOK, lead='文庫本の小説。', detail='ミクルは北の街に住んでいる。')
        for line in ('人気キャラとは言えるけど、順位は確認できないわ。', 'かなり人気よ。何位かは不明。'):
            self.assertIn('裏付け', verify(QUESTION, line, key, article))
        for line in ('人気が高いかは不明よ。', '人気キャラとは断定できないわ。'):
            self.assertFalse(verify(QUESTION, line, key, article))

    def test_implicit_order_still_requires_evidence_in_one_sentence(self):
        from ravora.wiki_evidence import verify
        key = (BOOK + NAME, ())
        article = dict(title=BOOK,lead='災害が起きた。',detail='ミクルは王子の家庭教師。')
        for line in ('災害には遭わなかったわ。後に王子の家庭教師になったわ。',
                     'ダリアの後、アリサに音楽を教えたよ。', '災害のときは王子の家庭教師をしていたよ。'):
            self.assertIn('断定できない', verify(LOOKUP, line, key, article), line)
        article['detail'] = 'ミクルは災害の時に王子の家庭教師を務めた。'
        self.assertFalse(verify(LOOKUP, '災害の時は王子の家庭教師をしていたよ。', key, article))
        self.assertIn('断定できない', verify(LOOKUP, '災害の前に王子の家庭教師になったよ。', key, article))
        q = 'そうじゃなくて、災害の時にもう家庭教師だったのでは？'
        self.assertIn('取り消す', verify(q, 'そこは違うよ。', key, None))

    def test_relative_answer_needs_both_roles_and_event_in_the_source(self):
        from ravora.wiki_evidence import verify
        key = (BOOK + 'の' + NAME, ('災害', '家庭教師'))
        text = '大災害と家庭教師はどっちが先なの？'
        article = dict(title=BOOK, lead='大災害が発生した。', detail='ミクルを家庭教師に迎えた。')
        for claim in ('家庭教師が先よ。', '災害のほうが先だよ。', '家庭教師の方が後です。',
                      'ミクルに教わった後、大災害が起きたわ。'):
            with self.subTest(claim=claim):
                self.assertIn('断定できない', verify(text, claim, key, article))
        self.assertFalse(verify(text, '家庭教師が先かは分からないわ。', key, article))
        article['detail'] = 'ミクルは災害の前に家庭教師になった。'
        self.assertFalse(verify(text, '家庭教師が先よ。', key, article))
        self.assertIn('断定できない', verify(text, '災害が先よ。', key, article))
        article['detail'] = 'ミクルは事故の前に家庭教師になった。'
        self.assertIn('断定できない', verify(text, '家庭教師が先よ。', key, article))
        article['detail'] = 'ミクルは災害の後に家庭教師になった。'
        self.assertFalse(verify(text, '災害の後に家庭教師になったよ。', key, article))
        self.assertFalse(verify(text, '災害のほうが先だよ。', key, article))

    def test_role_mention_does_not_identify_whose_personality_it_is(self):
        from ravora.wiki_evidence import verify
        text = '白銀物語のミクルの性格を教えて。'
        key = jawiki.request_key(text)
        article = dict(title=BOOK, lead='白銀物語は、架空の作品。',
                       detail='明るい性格で、師匠のミクルと別れた。')
        self.assertIn('性格', verify(text, 'ミクルは明るい性格よ。', key, article))
        article['detail'] = 'ミクルは穏やかな性格である。'
        self.assertFalse(verify(text, 'ミクルは穏やかな性格よ。', key, article))
        self.assertIn('性格', verify(text, 'ミクルは師匠のミクルと別れたわ。', key, article))

    def test_dispute_without_a_subject_never_resolves_to_an_unsourced_date(self):
        with jawiki.bind():
            jawiki.start('test', lambda: True, {})
            q = 'そうじゃなくて、災害の時は他の王子の家庭教師じゃなかった？'
            self.assertIsNone(jawiki.request_key(q, [exchange(QUESTION)]))
            self.assertIn('確かめ', jawiki.capability_reply(q, '後の話よ。'))
            self.assertFalse(jawiki.capability_reply('そうじゃなくて、他の曲。','分かった。'))
            self.assertFalse(jawiki.capability_reply(q + 'やめて。', '分かった。'))

    def test_height_separate_from_article(self):
        self.assertEqual(jawiki.query('ウィキペディアで架空塔の高さは何メートルか調べて。'), ('架空塔', ('高さ',)))
        self.assertEqual(jawiki.query('ウィキペディアで富士山の標高を調べて教えて。'), ('富士山', ('高さ',)))
        self.assertEqual(jawiki.query('架空塔の全高を調べて。'), ('架空塔', ('高さ',)))

    def test_spoken_wiki_prefix_and_hesitant_followup(self):
        self.assertEqual(jawiki.query('ええ、' + LOOKUP), (BOOK + NAME, ()))
        self.assertEqual(jawiki.query('おっしたらウィキペディアで七色堂ってないかな？調べてみてよ。'), ('七色堂', ()))
        self.assertEqual(jawiki.query('ええ山をウィキペディアで探して'), ('ええ山', ()))
        self.assertIsNone(jawiki.query('ええ、今日の天気をウィキペディアで調べて'))
        ask = 'えっと、そこは、えっと、何だっけ、ウィキペディアで探してよ。'
        self.assertEqual(jawiki.request_key(ask, [exchange(QUESTION)]), (BOOK + 'の' + NAME, ()))
        for other in ('待って。', 'そこまでの話題はやめて。', '違う。訂正するよ。'):
            self.assertIsNone(jawiki.request_key(ask, [exchange(QUESTION),exchange(other)]))
        self.assertIsNone(jawiki.request_key(ask, [exchange(QUESTION, interrupted=True)]))
        with jawiki.bind():
            jawiki.start('test', lambda: True, {})
            self.assertIn('名前', jawiki.capability_reply(ask, 'わかった。'))
            self.assertFalse(jawiki.capability_reply('待って。' + ask, 'わかった。'))
            vague = 'ねえ、ウィキペディアで探してよ。記事名は覚えてない。'
            self.assertIn('日本語版', jawiki.capability_reply(vague, '今は記事を探せないの。'))
            self.assertFalse(jawiki.capability_reply(vague, 'ライブのウェブ検索はできないわ。'))
            self.assertFalse(jawiki.capability_reply('同じ記事を探してよ。', '今は記事を探せないの。'))

    def test_other_character_and_book_data_are_not_numeric_evidence(self):
        from ravora.wiki_evidence import verify
        key = (BOOK + 'の' + NAME, ('人気',))
        article = dict(title=BOOK, lead='人気投票ではダリアが第3位。', detail='ミクルは旅に出た。ダリアは17歳。')
        self.assertIn('裏付け', verify(QUESTION, 'ミクルは人気投票で第3位よ。', key, article))
        self.assertIn('数字', verify(QUESTION, '17歳よ。', key, article))
        article.update(detail='ミクルは人気投票で第3位。')
        self.assertFalse(verify(QUESTION, '人気投票で第3位よ。', key, article))

    def test_target(self):
        self.assertEqual(jawiki.query('ウィキペディアでジャンパラってないかな調べてみてよ'), ('ジャンパラ', ()))
        self.assertEqual(jawiki.query(LOOKUP), (BOOK + NAME, ()))
        self.assertEqual(jawiki.query('北海道で検索して。'), ('北海道', ()))
        self.assertIsNone(jawiki.query('メールアドレスをウィキペディアで検索して'))
        self.assertIsNone(jawiki.query('前の話はやめて。北海道でウィキペディアで調べて'))

    def test_only_approved_questions_can_supply_the_subject(self):
        context = [exchange(QUESTION)]
        term = BOOK + 'の' + NAME
        self.assertEqual(jawiki.request_key('そこはウィキペディアで探してよ', context), (term, ()))
        self.assertEqual(jawiki.request_key('さっきの説明は本当？', context), (term, ()))
        self.assertEqual(jawiki.request_key('そんなに人気なの？', context), (term, ('人気',)))
        self.assertEqual(jawiki.request_key(NAME + 'って人気？', context), (term, ('人気',)))
        self.assertEqual(jawiki.request_key('ダリアって人気？', context), ('ダリア', ('人気',)))
        more = [*context, exchange(NAME + 'って人気？')]
        self.assertEqual(jawiki.request_key('それは本当？', more), (term, ('人気',)))
        self.assertEqual(jawiki.request_key('そこは…ウィキペディアで探してよ', more), (term, ('人気',)))
        self.assertIsNone(jawiki.request_key('北海道を検索しないで', more))
        self.assertIsNone(jawiki.request_key('駅前の店の前に車を置いたよ。', more))
        for prior in (exchange('それは何？', QUESTION), exchange('新しい話題にして'), exchange('今日の天気は？'),
                      exchange(QUESTION, interrupted=True), exchange('それはやめて'), exchange('北海道…の街って？')):
            self.assertIsNone(jawiki.request_key('そこはウィキペディアで探してよ', [*context, prior]), prior)
        self.assertIsNone(jawiki.request_key('それを調べて', [exchange('視聴者の話を覚えてる？')]))
        self.assertIsNone(jawiki.request_key('それを調べて', [exchange('どの人？', NAME)]))
        self.assertEqual(jawiki.request_key('それを調べて', [exchange('北海道')]), ('北海道', ()))

    def test_three_turn_limit_and_topic_change(self):
        history = [exchange(LOOKUP), exchange('魔力災害と家庭教師はどっちが先？'), exchange('それ本当？')]
        self.assertEqual(jawiki.request_key('そこはウィキペディアで探してよ', history),
                         (BOOK + NAME, ('災害','家庭教師')))
        self.assertIsNone(jawiki.request_key('それを調べて', [*history, exchange('いつ？')]))
        self.assertEqual(jawiki.request_key('北海道の歴史を教えて', history), ('北海道', ('歴史',)))

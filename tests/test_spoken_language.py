import json
from dataclasses import replace
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from ravora.conversation import MemoryStore, SpeechController
from ravora.providers import GeminiText, ProviderError
from ravora.settings import ProviderSettings
from ravora.spoken_language import FIXED, readable
from support import HTTP, Reaction, Speech
from test_twitch_voice_routing import envelope


class Replies(HTTP):
    def __init__(self, values):
        super().__init__()
        self.values = iter(values)

    def open(self, url, headers, payload):
        value = next(self.values)
        if isinstance(value, Exception):
            raise value
        reply = {'candidates':[{'content':{'parts':[{'text':json.dumps(value)}]},'finishReason':'STOP'}]}
        self.data = ('data: '+json.dumps(reply)+'\n\n').encode()
        return super().open(url, headers, payload)


class SpokenLanguageTests(unittest.TestCase):
    def failed_twitch_reply(self, *, fail_split=False, notice='voice_error', partial=False, cancel_retry=False):
        from ravora.spoken_language import _recording_path
        from test_twitch_playout import _wav_bytes
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch('ravora.spoken_language.ASSETS',root))
        settings = replace(ProviderSettings(), mode='cloud', api_enabled=True, memory_enabled=False,
                           language='ja-JP', character_enabled=True, monthly_reply_llm_usd=20)
        first = '今のところ夕方の便はまだ空いているみたいだから、出かける時間を少しずらしてみるのもいいと思うよ。'
        reply = first + '帰りの時間も確認しよう。'
        http = Replies([envelope('ja',.99,reply)])
        store = MemoryStore(root/'db')
        voice = Speech()
        voice.local = voice.streams_program_pcm = True
        voice.voice = 'ja-fixture'
        cancel = threading.Event()
        def speak(text, path, **kwargs):
            voice.calls.append(text)
            if partial:
                kwargs['on_pcm'](b'prefix')
            if len(voice.calls) == 1 or fail_split and len(voice.calls) == 3:
                raise ProviderError('LOCAL_TTS_HTTP_500')
            if cancel_retry:
                cancel.set()
            Path(path).write_bytes(_wav_bytes(.2))
            return dict(source='fixture',duration=.2)
        voice.create = speak
        _recording_path(notice,'ja',voice.voice,FIXED[notice]['ja']).write_bytes(_wav_bytes(.35))
        controller = SpeechController(settings,store,root,providers=(GeminiText(settings,http),Reaction(),voice))
        controller.language_voices = {'ja':voice,'en':Speech()}
        controller.language_voices['en'].voice = 'en-fixture'
        controller.program_pcm = lambda *args: None
        events = []
        try:
            metrics = controller.run('出発は何時がいいかな？','twitch:guest','turn',events.append,cancel)
        finally:
            controller.memory_worker.close()
        with store.connect() as db:
            spoken, status = db.execute('SELECT reply,status FROM conversation_turns WHERE turn_id="turn"').fetchone()
            jobs = db.execute("SELECT state FROM provider_calls WHERE provider='tts' ORDER BY prepared").fetchall()
        return voice.calls,events,metrics,spoken,status,jobs

    def test_twitch_500_withholds_both_parts_and_keeps_the_answer(self):
        calls,events,metrics,spoken,status,jobs = self.failed_twitch_reply()
        self.assertEqual(status,'completed',events[-1].get('code'))
        self.assertEqual(calls[0],''.join(calls[1:3]))
        self.assertIn('帰りの時間',spoken)
        self.assertEqual(metrics['reply_voice_recovery'][0]['outcome'],'split')
        audio = [e for e in events if e['kind']=='audio']
        self.assertEqual((audio[0]['text'],audio[0]['duration']),(calls[0],.4))
        self.assertEqual(jobs[:3],[('failed',),('accepted',),('accepted',)])

    def test_twitch_500_second_part_fails_only_recorded_notice_is_published(self):
        for notice in ('voice_error','clarify'):
            calls,events,metrics,spoken,status,jobs = self.failed_twitch_reply(fail_split=True,notice=notice)
            self.assertEqual(status,'completed',events[-1].get('code'))
            self.assertEqual((len(calls),spoken),(3,FIXED[notice]['ja']))
            self.assertEqual([e['text'] for e in events if e['kind'] in ('sentence','audio')],[spoken,spoken])
            self.assertEqual(metrics['reply_voice_recovery'][0]['notice'],notice)
            self.assertEqual(jobs,[('failed',),('accepted',),('failed',),('accepted',)])

    def test_no_retry_after_pcm_or_publication_after_cancel(self):
        for options,count in ((dict(partial=True),1),(dict(cancel_retry=True),2)):
            calls,events,*_ = self.failed_twitch_reply(**options)
            self.assertEqual(len(calls),count)
            self.assertFalse(any(e['kind']=='audio' for e in events))

    def run_turn(self, comment, replies):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = replace(ProviderSettings(), mode='cloud', api_enabled=True, memory_enabled=False,
                        character_enabled=True, monthly_reply_llm_usd=20, gemini_model='gemini-3.5-flash-lite')
            http = Replies(replies)
            store = MemoryStore(root/'db')
            voices = {lang:Speech() for lang in ('en','ja')}
            for lang, voice in voices.items():
                voice.voice,voice.local = lang+'-fixture', True
            controller = SpeechController(s,store,root,providers=(GeminiText(s,http),Reaction(),voices['en']))
            controller.language_voices=voices
            events=[]
            try:
                m=controller.run(comment,'viewer','private',events.append,threading.Event())
            finally:
                controller.memory_worker.close()
            self.assertEqual(events[-1]['kind'],'complete',events[-1].get('code'))
            with store.connect() as db:
                ledger=db.execute("SELECT p.state,p.attempted,json_extract(p.summary,'$.purpose') FROM provider_calls p WHERE p.provider='gemini' ORDER BY p.prepared").fetchall()
            self.assertEqual([e['text'] for e in events if e['kind']=='sentence'],voices['en'].calls+voices['ja'].calls)
            return m, voices, ledger, http.calls

    def test_rejects_wrong_tail_before_prefix_and_repairs_once(self):
        original='Right, I can tell you about that! '+('The opening is safe. '*4)+'そうみたいだね。'
        correct='Right, my English voice uses Kokoro.'
        m,v,ledger,calls=self.run_turn('Ah, not Qwen3!', [envelope('en',.95,original),envelope('ja',1,correct)])
        self.assertEqual(v['en'].calls,[correct]);self.assertEqual(v['ja'].calls,[])
        self.assertEqual(ledger,[('accepted',1,None),('accepted',1,'speech_language_repair')])
        self.assertEqual(m['speech_language_guard']['outcome'],'repaired')
        self.assertEqual(calls[1][2]['contents'][-1]['parts'][-1]['text'],'Ah, not Qwen3!')

    def test_russian_and_other_requested_languages_use_available_phrase(self):
        for comment, flagged in [('Можешь говорить по русски я не понимаю на других языках',False),
                                 ('Is it possible for us to keep talking in Italian instead?',True)]:
            r=envelope('und',.3,'Конечно, давай перейдем на русский.')
            if flagged:r['unsupported_language_requested']=True
            m,v,ledger,_=self.run_turn(comment,[r])
            self.assertEqual(v['en'].calls,[FIXED['available']['en']]);self.assertEqual(len(ledger),int(flagged))
            self.assertEqual(m['speech_language_guard']['outcome'],'available')

    def test_repair_failure_uses_safe_phrase_without_third_call(self):
        for failure in (envelope('en',1,'また失敗。'),ProviderError('CONNECTION_FAILED')):
            m,v,ledger,_=self.run_turn('Ah, not Qwen3!',[envelope('en',.95,'そうみたい。'),failure])
            self.assertEqual(v['en'].calls,[FIXED['clarify']['en']])
            self.assertEqual(len(ledger),2);self.assertEqual(m['speech_language_guard']['outcome'],'clarify')
            self.assertIn(ledger[-1][0],('failed','outcome_unknown'))

    def test_clean_turns_keep_one_generation(self):
        for lang,comment,text in [('en','What engine?','My voice is Kokoro-82M.'),('ja','英語音声は？','英語はKokoro-82Mだよ。')]:
            m,v,ledger,_=self.run_turn(comment,[envelope(lang,1,text)])
            self.assertEqual(v[lang].calls,[text]);self.assertEqual(len(ledger),1)
            self.assertNotIn('speech_language_guard',m)
        self.assertFalse(readable('Привет!','en'));self.assertFalse(readable('Hello there.','ja'))

    def test_clear_input_pins_first_request_and_voice(self):
        for lang, other, comment, answer, target in (
            ('en','ja','Ah, not Qwen3!','My voice is Kokoro.','US English'),
            ('ja','en','今日はどうだった？','楽しかったよ。','natural Japanese'),
        ):
            m,v,ledger,calls = self.run_turn(comment,[envelope(other,.99,answer)])
            self.assertEqual(len(ledger),1)
            self.assertIn('studio selected '+target,calls[0][2]['systemInstruction']['parts'][0]['text'])
            self.assertEqual(m['tts_route']['decision'],'local_clear')
            self.assertEqual(v[lang].calls,[answer])

    def test_ambiguous_inputs_preserve_original_routing(self):
        from ravora.spoken_language import clear_reply_language
        for comment in ('Qwen3?', 'The Baltic Crusades', 'The Who?', 'ひなた', '明日の予定', 'What is 花音?',
                        '英語で答えて', 'Can you reply in Russian?', 'Who is “Ray”?', 'Hola amigo',
                        'Что это?', 'I see @viewer', 'https://example.org/what-is-it'):
            self.assertIsNone(clear_reply_language(comment),comment)

    def test_one_known_name_is_spoken_without_regeneration(self):
        m,v,ledger,_ = self.run_turn('Ah, not Qwen3!',[envelope('en',1,'My voice is 花音.')])
        self.assertEqual(v['en'].calls,['My voice is Kanon.'])
        self.assertTrue(m['tts_name_normalized'])
        self.assertEqual(len(ledger),1)
        from ravora.spoken_language import normalize_voice_name
        for text in ('My voice is 花音です。','My voice is 未知.', '花音', 'My voice is 花音 and 花音.'):
            self.assertEqual(normalize_voice_name(text,'en'),text)

    def test_quotes_and_single_word_wrong_language(self):
        from ravora.spoken_language import explicit_unsupported_request
        for text in ('Я не хочу говорить по-русски.', 'Can you speak Russian or English?', 'Can you speak English?',
                     'Можешь говорить по русски или по японски?', 'Is “Can you speak Russian?” grammatical?'):
            self.assertFalse(explicit_unsupported_request(text))
        for text in ('Can you speak Russian?', 'ロシア語で話せる？'):
            self.assertTrue(explicit_unsupported_request(text))
        self.assertFalse(readable('Hello!', 'ja'))
        self.assertTrue(readable('Qwen3.', 'ja'))
        self.assertTrue(readable('Kokoro-82Mだよ。','ja'))

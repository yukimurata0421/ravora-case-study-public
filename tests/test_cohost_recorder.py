"""実マイク・認証情報を使わずに収録と保存の境界を確認する。"""
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import tempfile
from threading import Event, Thread
import time
import unittest
import wave

try:
    import numpy
    import av
except ModuleNotFoundError:
    raise unittest.SkipTest('音声オプションが必要')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from cohost_recorder_web import Studio, RecordingHandler
from cohost_ten import Course, windows
from record_cohost import BASIC, TAKES, RATE, ROOT, RequestError, analyze_takes, exclusive, latest, reading_examples, save, show_status
from ravora.developer_http import DeveloperHTTP


class RecordingTests(unittest.TestCase):
    def test_short_script_matches_example(self):
        example = (ROOT / 'examples' / 'cohost-recording.txt').read_text()
        self.assertEqual(example.splitlines(), [f'{i} {style} {line}' for i, (_, style, line, _) in enumerate(TAKES, 1)])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.pcm = b'\0\x01'*RATE

    def test_latest_take_replaces_warning_in_progress_only(self):
        from contextlib import redirect_stdout
        import io
        save(self.root,4,self.pcm[:RATE])
        with redirect_stdout(io.StringIO()) as out:
            show_status(self.root)
        self.assertIn('要確認 5',out.getvalue())
        save(self.root,4,self.pcm*3)
        with redirect_stdout(io.StringIO()) as out:
            show_status(self.root)
        self.assertIn('基本 1/18',out.getvalue())
        self.assertIn('要確認 なし',out.getvalue())

    def test_ten_minute_script_uses_new_language_and_two_situations_per_label(self):
        course = Course()
        self.assertEqual(len(course.cues), 12)
        self.assertTrue(570 <= sum(course.summary()['estimated']) <= 630)
        labels = [row[0] for row in course.items]
        self.assertEqual(len(set(labels)), 6)
        self.assertCountEqual(labels[:6], labels[6:])
        replies = [text for _,_,line,_ in course.items for text in line.splitlines()]
        self.assertEqual(len(replies), 120)
        self.assertEqual(len(set(replies)), 120)
        self.assertFalse(set(replies).intersection(row[2] for row in TAKES))

    def test_silence_and_short_internal_pauses_do_not_create_spurious_examples(self):
        self.assertEqual(windows(bytes(2*RATE)), [])
        voice = (5000*numpy.sin(2*numpy.pi*150*numpy.arange(RATE)/RATE)).astype('<i2').tobytes()
        raw = bytes(RATE) + voice + bytes(RATE//2) + voice + bytes(RATE*2) + voice
        spans = windows(raw)
        self.assertEqual(len(spans), 2)
        self.assertEqual(spans[0]['start_ms'], 500)
        # 250msの間は20ms窓に揃わない。境界の推定は窓1つ分まで。
        self.assertAlmostEqual(spans[1]['silence_before_ms'], 1000, delta=20)
        self.assertAlmostEqual(spans[1]['end_ms'], 4750, delta=20)

    def test_ten_minute_web_labels_are_explicit_and_older_takes_survive(self):
        course = Course()
        studio = Studio(self.root, lambda *_: self.pcm*2, course=course)
        for command in ('save', 'label/happy'):
            result = studio.command('start', 0, '')
            studio.worker.join(2)
            key = result['take']
            with self.assertRaises(RequestError):
                studio.command('label/bad', 0, key)
            self.assertEqual(studio.state, 'review')
            data = studio.command(command, 0, key)
            self.assertEqual(data['index'], 1)
            record = json.loads(latest(self.root, 0, items=course.items).read_text())
            self.assertEqual(record['self_label'], 'happy' if command != 'save' else None)
            self.assertFalse(record['prompt_is_transcript'])
            self.assertEqual(record['intent'], 'plain')
            self.assertEqual(len(record['spans']), 1)
            self.assertEqual(record['label_scope'], 'scene' if command != 'save' else None)
        self.assertEqual(len(list(self.root.glob('*.wav'))), 2)
        self.assertIsNone(latest(self.root,0))
        again = Studio(self.root, course=course)
        self.assertEqual(again.index, 1)
        self.assertEqual(sum(again.duration), 2)

    def test_silent_scene_cannot_be_confirmed_as_emotion(self):
        studio = Studio(self.root, lambda *_: bytes(2*RATE), course=Course())
        r = studio.command('start', 2, '')
        studio.worker.join(2)
        with self.assertRaises(RequestError):
            studio.command('label/annoyed', 2, r['take'])
        self.assertFalse(list(self.root.glob('*.wav')))
        studio.command('discard', 2, r['take'])

    def test_terminal_confirmation_resume_and_offline_status(self):
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from record_cohost import menu
        import io
        course = Course()
        out = io.StringIO()
        with patch('record_cohost.capture', return_value=self.pcm) as mic, redirect_stdout(out):
            with patch('builtins.input', side_effect=['', 'y', '', 'u', 'q']):
                menu(self.root, course=course)
            with patch('builtins.input', return_value='q'):
                menu(self.root, course=course)
            course.report(self.root, analyze=True)
            self.assertEqual(mic.call_count, 2)
        self.assertIn('保存 2/12 場面', out.getvalue())
        self.assertIn('本人の指定あり 1場面', out.getvalue())
        self.assertEqual(out.getvalue().count('【03 / 12】'), 2)

    def test_numbering_and_script(self):
        self.assertEqual((BASIC,len(TAKES)), (18,30))
        for pos in [4,8]:
            self.assertEqual(len(set(row[2] for row in TAKES[pos:pos+4])),1)
            self.assertEqual(len(set(row[0] for row in TAKES[pos:pos+4])),4)
        for row in TAKES:
            self.assertIn(row[2],(ROOT / 'examples' / 'cohost-recording.txt').read_text())

    def test_duplicate_recording_leaves_existing_audio_unchanged(self):
        first = save(self.root,1,self.pcm)
        save(self.root,1,self.pcm*2)
        self.assertEqual(len(list(self.root.glob('*.wav'))),2)
        with wave.open(str(self.root / first['file'])) as wavefile:
            self.assertEqual((wavefile.getframerate(),wavefile.getnchannels()),(48000,1))
            self.assertEqual(wavefile.readframes(RATE),self.pcm)
        self.assertEqual(first['purpose'],'local_evaluation_only')
        self.assertIsNotNone(latest(self.root,1))
        self.assertIsNone(latest(self.root,2))
        with exclusive(self.root):
            with self.assertRaises(SystemExit), exclusive(self.root):
                self.fail('duplicate')

    def test_offline_comparison_uses_fixed_talk_reference_and_no_mic(self):
        from contextlib import redirect_stdout
        from unittest.mock import patch
        import io
        def tone(hz, seconds):
            t = numpy.arange(seconds*RATE)/RATE
            return (5000*numpy.sin(2*numpy.pi*hz*t)).astype('<i2').tobytes()
        for i in (1, 2, 3):
            save(self.root,i,tone(100,9))
        for i in (4, 5):
            save(self.root,i,tone(200,2))
        before = set(self.root.iterdir())
        with patch('record_cohost.capture_command',side_effect=AssertionError), \
             patch('ravora.host_ser.Recognizer.prepare',return_value='unavailable'), \
             patch('ravora.host_ser.Recognizer.infer',return_value=('', 'unavailable')), \
             redirect_stdout(io.StringIO()) as out:
            analyze_takes(self.root)
        self.assertEqual(out.getvalue().count('基準差 +12.0半音'),2)
        self.assertIn('出だし ', out.getvalue())
        self.assertNotIn('返事まで', out.getvalue())
        self.assertEqual(set(self.root.iterdir()),before)

    def test_replay_uses_only_pinned_recordings_and_separates_reference_from_target(self):
        from hashlib import sha256
        from check_cohost_dialogue import recorded_inputs, recorded_end
        manifest = {}
        for i in (4, 8, 9, 10):
            filename = save(self.root, i, self.pcm)['file']
            manifest[str(i+1)] = dict(name=filename, hash=sha256((self.root / filename).read_bytes()).hexdigest())
        save(self.root, 4, self.pcm*2)
        save(self.root, 11, self.pcm)
        cases, pcm = recorded_inputs(self.root, manifest, [5])
        self.assertEqual([c['number'] for c in cases], [5])
        self.assertEqual(pcm[4], self.pcm)
        self.assertNotIn(11, pcm)
        self.assertEqual(len(reading_examples(self.root, recordings=pcm)[4]), 3)
        self.assertFalse(len(recorded_end(bytes(2*RATE) + self.pcm[:RATE//10])))
        with self.assertRaises(ValueError):
            recorded_inputs(self.root, manifest, [6])
        with self.assertRaises(ValueError):
            recorded_inputs(self.root, {'5': dict(manifest['5'], name='../'+manifest['5']['name'])})
        with self.assertRaises(ValueError):
            recorded_inputs(self.root, {'5': dict(manifest['5'], hash='0'*64)})

    def test_other_line_only_and_latest_valid_recording(self):
        for i in range(4,11):
            t = numpy.arange(RATE)/RATE
            save(self.root,i,(5000*numpy.sin(2*numpy.pi*(100+10*i)*t)).astype('<i2').tobytes())
        groups = reading_examples(self.root)
        self.assertEqual(set(groups),set(range(4,11)))
        for i in range(4,8):
            self.assertEqual(len(groups[i]),3)
            self.assertTrue(all(f.pitch > 175 for _,f in groups[i]))
        for i in range(8,11):
            self.assertEqual(len(groups[i]),4)
            self.assertTrue(all(f.pitch < 175 for _,f in groups[i]))
        save(self.root,4,self.pcm[:RATE])
        self.assertNotIn(4,reading_examples(self.root))

    def test_only_confirmed_take_is_saved(self):
        studio = Studio(self.root,lambda *_:self.pcm)
        for action in ('discard','save'):
            r = studio.command('start',5,'')
            studio.worker.join(2)
            self.assertEqual(studio.state,'review')
            with self.assertRaises(RequestError):
                studio.command('save',5,'stale')
            self.assertFalse(list(self.root.glob('*.wav')))
            self.assertEqual(studio.command('audio',5,r['take'])[:4],b'RIFF')
            studio.command(action,5,r['take'])
            self.assertEqual(studio.raw,b'')
        self.assertEqual(json.loads(latest(self.root,5).read_text())['intent'],'joy')

    def test_disconnect_cancels_and_does_not_save(self):
        gate=Event()
        def capture(_,seconds,action,progress):
            gate.wait(1)
            return b'' if action()=='cancel' else self.pcm
        studio=Studio(self.root,capture)
        studio.command('start',0,'')
        with self.assertRaises(RequestError):
            studio.command('start',1,'')
        studio.lease=time.monotonic()-1
        gate.set()
        studio.worker.join(2)
        self.assertEqual(studio.state,'idle')
        self.assertFalse(list(self.root.iterdir()))

    def test_no_mic_before_authenticated_start(self):
        opened=Event()
        studio=Studio(self.root,lambda *_:opened.set())
        with DeveloperHTTP(studio,'local-test',0,handler=RecordingHandler) as http:
            thread=Thread(target=http.serve_forever,daemon=True)
            thread.start()
            try:
                for headers,status in [({},401),({'Authorization':'Bearer local-test','Origin':'https://example.org'},403),
                                       ({'Authorization':'Bearer local-test'},200)]:
                    conn=HTTPConnection(*http.server_address, timeout=3)
                    cmd='status' if status==200 else 'start'
                    conn.request('POST','/record',json.dumps(dict(cmd=cmd,index=0,take='')),
                                 {'Content-Type':'application/json',**headers})
                    self.assertEqual(conn.getresponse().status,status)
                    conn.close()
                    self.assertFalse(opened.is_set())
            finally:
                http.shutdown()
                thread.join(2)

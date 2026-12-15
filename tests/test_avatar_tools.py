"""Reproduce the avatar tools without a voice engine or graphics device."""
from importlib.util import find_spec
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

if any(find_spec(name) is None for name in ("numpy", "PIL")):
    raise unittest.SkipTest("Install the avatar extra to test the avatar tools.")

import numpy as np

SCRIPTS = Path(__file__).resolve().parents[1] / "avatar" / "scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import build_demo_audio as audio
    import jev_lipsync_bridge as bridge
    import validate_parts as parts


class AvatarTools(unittest.TestCase):
    def test_metadata_matches_the_packaged_rig(self):
        meta = parts.measure(parts.ASSETS / "parts")
        self.assertEqual(meta, json.loads((parts.ASSETS / "parts_meta.json").read_text()))
        self.assertEqual(len(meta["parts"]), 27)
        for side in "LR":
            self.assertEqual(len(meta["sclera_contours"][side]), 64)
            self.assertEqual(meta["parts"]["eye_hl_" + side]["pivot"],
                             meta["parts"]["eye_iris_" + side]["pivot"])

    def test_bad_eye_mask_fails_instead_of_shortening_the_polygon(self):
        alpha = np.full((12, 48), 255, dtype=np.uint8)
        alpha[:, 13] = 0
        with self.assertRaises(ValueError):
            parts.contour(alpha)

    def test_scores_cover_the_palette_and_reject_out_of_range(self):
        poses = [bridge.example_pose(i) for i in range(8)]
        self.assertEqual([p["preset"] for p in poses], [
            "neutral", "soft_smile", "smile", "shy", "allure", "surprise", "troubled", "tease"])
        with self.assertRaises(ValueError):
            bridge.map_jev_to_avatar({"scores": {"joy": float("nan")}})

    def test_zero_moras_and_silence(self):
        pcm, query = audio.tones(0)
        spans = audio.extract_vowel_spans(query, pcm)
        self.assertEqual("".join(v for _, _, v in spans), "aiueo")
        self.assertEqual(audio.extract_vowel_spans(query, np.zeros_like(pcm)), [])
        for mora in query["accent_phrases"][0]["moras"]:
            mora["vowel_length"] = 0.1
        timed = audio.extract_vowel_spans(query, pcm)
        self.assertAlmostEqual(timed[0][0], 0.04 * 0.5 / 0.6)
        self.assertLessEqual(timed[-1][1], len(pcm) / audio.SR)

    def test_pitch_and_compensating_speed(self):
        pcm = np.rint(8000 * np.sin(2 * np.pi * 440 * np.arange(audio.SR) / audio.SR))
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav:
            wav.setparams((1, 2, audio.SR, 0, "NONE", "not compressed"))
            wav.writeframes(pcm.astype("<i2").tobytes())
        with patch.object(audio, "UnixConn") as channel:
            response = channel.return_value.getresponse.return_value
            response.status = 200
            response.read.side_effect = [b'{"accent_phrases":[]}', buf.getvalue()]
            out, query = audio.aivis_synth("sample", "unused")
        ratio = 2 ** (-0.80 / 12)
        self.assertAlmostEqual(query["speedScale"], 1 / ratio, places=5)
        self.assertEqual(len(out), round(audio.SR / ratio))
        peak = np.argmax(abs(np.fft.rfft(out))) * audio.SR / len(out)
        self.assertAlmostEqual(peak, 440 * ratio, delta=0.5)

    def test_demo_clocks_and_pose_validation(self):
        if any(find_spec(m) is None for m in ("av", "websocket")):
            self.skipTest("Install youtube-live for the renderer")
        with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
            from render_demo_video import poses
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "demo"
            timeline = audio.build(directory)
            path = directory / "demo_audio.wav"
            self.assertEqual(len(poses(timeline, path)), 8)
            self.assertEqual(timeline["total_frames"], 168)
            self.assertTrue(set("AIUEO").issubset(timeline["vowels"]))
            timeline["mouth_open"].pop()
            with self.assertRaises(ValueError):
                poses(timeline, path)
            with self.assertRaises(FileExistsError):
                audio.build(directory)

"""48 kHz の処理と分割を合成波で確認する。モデル・マイクは使わない。"""
import unittest

from ravora.irodori_decode import preview_at, studio_tiles

try:
    import numpy as np
    from ravora.irodori_audio import RATE, StudioAudio, loudness, shape
except ImportError as exc:
    if exc.name not in ('scipy','numpy'):
        raise
    np = None


class DecoderTests(unittest.TestCase):
    def test_tiny_tail_is_not_sent_separately(self):
        self.assertFalse(preview_at(9, 100000))
        for position in (18, 54):
            self.assertFalse(preview_at(position, position*1920+4800))
            self.assertTrue(preview_at(position, position*1920+4802))

    @unittest.skipIf(np is None, 'requires audio dependencies')
    def test_convolution_uses_the_neighboring_real_frames(self):
        def up(rate):
            def forward(x):
                data = np.repeat(x, rate, axis=-1)
                return np.apply_along_axis(lambda a: np.convolve(a, [1, 2, 1], 'same'), -1, data)
            return forward

        class Codec:
            blocks = [up(n) for n in (12, 10, 8, 2)]
            def projection(self, x):return x[:, :1, :]
            def intro(self, x):return x
            def post(self, x):return x
        codec = Codec()
        z = np.arange(32*29).reshape(1, 32, 29)
        full = codec.projection(z)
        for block in codec.blocks:
            full = block(full)
        for n in (1, 9, 18, 32):
            raw = np.concatenate(list(studio_tiles(codec, z, frames=n)), axis=-1)
            np.testing.assert_array_equal(raw, full)
        for bad in (z[:, :, :0], z[:, :31, :]):
            with self.assertRaises(ValueError):
                next(studio_tiles(codec, bad))


@unittest.skipIf(np is None, 'requires audio dependencies')
class StudioAudioTests(unittest.TestCase):
    def tone(self):
        t = np.arange(RATE*3)/RATE
        x = .22*np.sin(2*np.pi*230*t)+.12*np.sin(2*np.pi*460*t)
        x[:RATE//5] = 0
        return x

    def test_stereo_and_nonfinite_bad_packets_fail(self):
        for value in (np.zeros((2, RATE)), np.ones(4799), np.full(RATE, np.nan), np.zeros(RATE)):
            with self.assertRaises(ValueError):
                StudioAudio('warm').push(value, final=True)

    def test_loudness_and_resampling(self):
        x = self.tone()
        pcm, native = StudioAudio('serious').push(x, final=True)
        self.assertEqual(len(native), len(pcm))
        self.assertLess(abs(loudness(native)+20), .1)
        self.assertLess(max(abs(native)), .83)
        self.assertAlmostEqual(np.max(np.abs(np.frombuffer(pcm, '<i2')/32768)), max(abs(native)), delta=.001)

    def test_preview_is_continuous_and_does_not_duplicate_the_join(self):
        x = self.tone()
        out = StudioAudio('warm')
        a = out.push(x[:18*1920], final=False)
        with self.assertRaisesRegex(ValueError, 'ORDER'):
            out.push(x[:18*1920], final=False)
        b = out.push(x[:54*1920], final=False)
        c = out.push(x, final=True)
        self.assertEqual(out.cut, 130*48)
        self.assertEqual(len(out.joins), 2)
        combined = np.concatenate([part[1] for part in (a, b, c)])
        self.assertEqual(len(combined), len(x)-out.cut)
        self.assertEqual(len(combined), len(a[0]+b[0]+c[0]))
        self.assertLess(np.max(abs(np.diff(combined[RATE//3:]))), .025)
        with self.assertRaises(ValueError):
            out.push(x, final=True)

    def test_pitch_rule_is_applied_once_only_to_the_higher_roles(self):
        try:
            import parselmouth
        except ImportError:
            self.skipTest('requires praat-parselmouth')
        for label, expected in (('warm', 230), ('normal', 230*2**(1.05/12))):
            y = shape(self.tone(), label)
            self.assertEqual(len(y), RATE*3)
            peak = np.argmax(np.abs(np.fft.rfft(y[RATE:2*RATE])))
            self.assertAlmostEqual(peak, expected, delta=1)


if __name__ == '__main__':
    unittest.main()

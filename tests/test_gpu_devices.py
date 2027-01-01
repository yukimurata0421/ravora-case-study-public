import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ravora.gpu_devices import card, resolve, select_cuda


class TestGpuDevices(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home = Path(d.name)
        env = patch.dict(os.environ, {'HOME': d.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        card.cache_clear()
        self.addCleanup(card.cache_clear)
        self.uuid = 'GPU-00000000-0000-0000-0000-000000000001'

    def test_device_minor_is_not_the_cuda_index(self):
        path = self.home/'0000:04:00.0'
        path.mkdir()
        (path/'information').write_text(f'Model: NVIDIA Test\nGPU UUID: {self.uuid}\nDevice Minor: 7\n')
        target = resolve(self.uuid, self.home)
        self.assertEqual(target.nodes, ('/dev/nvidia7', '/dev/nvidiactl', '/dev/nvidia-uvm'))
        self.assertEqual(target.cuda, self.uuid)
        self.assertEqual(target.name, 'NVIDIA Test')

    def test_missing_card_is_not_replaced(self):
        with self.assertRaises(RuntimeError):
            resolve(self.uuid, self.home)
        for target in ('0', 'GPU-0000', self.uuid + ',1'):
            with self.assertRaises(ValueError):
                resolve(target, self.home)

    def test_legacy_keeps_explicit_cuda_mask(self):
        os.environ['CUDA_VISIBLE_DEVICES'] = ''
        select_cuda('voice')
        self.assertEqual(os.environ['CUDA_VISIBLE_DEVICES'], '')
        self.assertEqual(card('video').node, '/dev/nvidia0')

    def test_broken_config_stops_instead_of_using_zero(self):
        p = self.home/'gpu.env'
        os.environ['RAVORA_GPU_CONFIG'] = str(p)
        with self.assertRaises(FileNotFoundError):
            card('voice')
        p.write_text('RAVORA_VIDEO_GPU=' + self.uuid)
        with self.assertRaises(ValueError):
            card('voice')
        with self.assertRaises(ValueError):
            card('not-a-role')

    def test_voice_and_video_have_independent_targets(self):
        p = self.home/'gpu.env'
        os.environ['RAVORA_GPU_CONFIG'] = str(p)
        video = self.uuid[:-1] + '2'
        p.write_text(f'RAVORA_VIDEO_GPU={video}\nRAVORA_VOICE_GPU={self.uuid}\n')
        with patch('ravora.gpu_devices.resolve', side_effect=lambda value: value):
            self.assertEqual(card('voice'), self.uuid)
            self.assertEqual(card('video'), video)

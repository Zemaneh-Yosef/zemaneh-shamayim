"""Backend routing without a CUDA dependency. Run with python tests/test_cuda_selection.py."""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zemaneh_shamayim.terrain import kernel


class Selection(unittest.TestCase):
    def setUp(self):
        self.gpu = Mock(calls=0)
        state = patch.multiple(kernel, _gpu=self.gpu, _mode="auto", _selected=False, _dll=Mock())
        state.start()
        self.addCleanup(state.stop)
        self.args = (None, 0., 0., 0., range(256), range(256))

    def test_cpu_only(self):
        with patch.object(kernel, "_dll", None):
            self.assertFalse(kernel.available())
            self.assertIsNone(kernel.sampler())
        with patch.object(kernel, "_mode", "rust"):
            self.assertIsNone(kernel.sampler())
        with patch.object(kernel, "_gpu", None), patch.dict(sys.modules, {"cuda": None}):
            self.assertIsNone(kernel.sampler())
            self.assertTrue(kernel.available())

    def trial(self, value, seconds):
        def calculate(gpu, *args):
            if gpu is not None:
                self.gpu.calls += 1
            return (np.array([value if gpu else 1.]), [[]])

        with patch.object(kernel, "_angles", calculate), patch.object(kernel.time, "perf_counter",
                                                                     side_effect=[0, seconds, 2, 3]):
            result = kernel.angles(*self.args)
            self.assertEqual(result[0][0], 1.)

    def test_wrong_last_bit(self):
        self.trial(np.nextafter(1., 2.), .2)
        self.assertIsNone(kernel.sampler())
        self.gpu.release.assert_called_once()

    def test_slow(self):
        self.trial(1., 1.2)
        self.assertIsNone(kernel.sampler())

    def test_fast_and_identical(self):
        self.trial(1., .5)
        self.assertTrue(kernel._selected)
        self.assertIs(kernel.sampler(), self.gpu)

    def test_device_failure(self):
        def grid(*args):
            for i in range(3):
                args[6][i] = 0
            return 1
        kernel._dll.kernel_grid.side_effect = grid
        self.gpu.run.side_effect = RuntimeError("device lost")
        tiles = Mock()
        tiles.tile.return_value = None
        self.assertIsNone(kernel._fixed(self.gpu, kernel._Params(), np.ones(2), np.ones(3), tiles, None))
        self.assertIsNone(kernel.sampler())
        self.assertTrue(kernel.available())


if __name__ == "__main__":
    unittest.main()

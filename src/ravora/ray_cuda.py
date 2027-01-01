"""日本語番組の音声認識と音程変換で、Kanon と同じ CUDA 12 ライブラリを使う。"""
import ctypes as ct
from functools import lru_cache
from pathlib import Path
import threading

from ravora.adapters.errors import ProviderError

LIB = Path.cwd() / 'state/tts/aivis-1.2.0/cuda'


@lru_cache(maxsize=None)
def library(name):
    try:
        return ct.CDLL(str(LIB / name), mode=ct.RTLD_GLOBAL)
    except OSError as exc:
        raise ProviderError('RAY_CUDA_LIBRARY_UNAVAILABLE') from exc


def load_speech_libraries():
    for name in ('libcudart.so.12', 'libcublas.so.12', 'libcudnn.so.9'):
        library(name)


# Bound peak device allocations when a viewer replies during a news render.
_pitch_lock = threading.Lock()


def _call(func, *args):
    code = func(*args)
    if code:
        raise ProviderError('RAY_CUDA_FAILED_' + func.__name__ + '_' + str(code))


def stretch(pcm, n, m):
    """Real FFT resampling. The inverse cuFFT is unnormalised, so scale by 1/n."""
    import numpy as np
    from contextlib import ExitStack

    with _pitch_lock, ExitStack() as stack:
        rt = library('libcudart.so.12')
        fft = library('libcufft.so.11')
        def allocate(size):
            ptr = ct.c_void_p()
            _call(rt.cudaMalloc, ct.byref(ptr), ct.c_size_t(size))
            stack.callback(rt.cudaFree, ptr)
            _call(rt.cudaMemset, ptr, 0, ct.c_size_t(size))
            return ptr

        def transform(length, kind, kernel, source, result):
            plan = ct.c_int()
            _call(fft.cufftPlan1d, ct.byref(plan), length, kind, 1)
            try:
                _call(kernel, plan, source, result)
            finally:
                fft.cufftDestroy(plan)

        raw = np.ascontiguousarray(pcm, dtype=np.float32)
        count = round(len(raw)*m/n)
        data = allocate(m*4)
        bins = allocate((m//2+1)*8)
        _call(rt.cudaMemcpy, data, ct.c_void_p(raw.ctypes.data), ct.c_size_t(raw.nbytes), 1)
        transform(n, 0x2a, fft.cufftExecR2C, data, bins)
        if not n % 2:
            # The old Nyquist bin is now one member of a conjugate pair.
            at = ct.c_void_p(bins.value + (n//2)*8)
            edge = ct.c_float()
            _call(rt.cudaMemcpy, ct.byref(edge), at, 4, 2)
            edge.value *= .5
            _call(rt.cudaMemcpy, at, ct.byref(edge), 4, 1)
        transform(m, 0x2c, fft.cufftExecC2R, bins, data)
        output = np.empty(count, dtype=np.float32)
        _call(rt.cudaMemcpy, ct.c_void_p(output.ctypes.data), data, ct.c_size_t(output.nbytes), 2)
        return output

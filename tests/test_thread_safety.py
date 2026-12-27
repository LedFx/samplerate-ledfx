import gc
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

import samplerate

IN_USE = "already in use"


def run_in_threads(*targets):
    """Run each target in its own thread, all at once; re-raise the first error."""
    barrier = threading.Barrier(len(targets))

    def run(target):
        barrier.wait()
        target()

    with ThreadPoolExecutor(len(targets)) as pool:
        for future in [pool.submit(run, target) for target in targets]:
            future.result()


def unless_in_use(call, *args, **kwargs):
    """Return call(), or None if another thread is using the resampler."""
    try:
        return call(*args, **kwargs)
    except RuntimeError as error:
        if IN_USE not in str(error):
            raise
        return None


def test_callback_resampler_clone_outlives_original():
    x = np.arange(4096, dtype=np.float32)
    original = samplerate.CallbackResampler(lambda: x.copy(), 1.0, "linear")
    original.read(100)  # libsamplerate now points into original's buffer
    clone = original.clone()
    del original
    gc.collect()
    _junk = [np.full(4096, -1.0, np.float32) for _ in range(200)]  # reuse freed memory
    y = clone.read(1000)
    assert y.min() >= 0


def test_reentrant_use_raises():
    # The same guard stops two threads driving one resampler while the GIL is
    # released; re-entering from the callback triggers it deterministically.
    def callback():
        resampler.read(10)
        return np.ones(256, np.float32)

    resampler = samplerate.CallbackResampler(callback, 1.0, "linear")
    with pytest.raises(RuntimeError, match="already in use"):
        resampler.read(10)


@pytest.mark.parametrize(
    "method",
    [
        lambda r: r.process(np.zeros((10, 2), np.float32), 1.0),
        lambda r: r.set_ratio(1.0),
        lambda r: r.reset(),
        lambda r: r.clone(),
    ],
    ids=["process", "set_ratio", "reset", "clone"],
)
def test_every_method_raises_while_another_thread_resamples(method):
    resampler = samplerate.Resampler("sinc_best", 2)
    # Large enough that a call takes some tens of milliseconds.
    data = np.zeros((20000, 2), np.float32)
    stop = threading.Event()

    def resample():
        while not stop.is_set():
            unless_in_use(resampler.process, data, 1.0, release_gil=True)

    with ThreadPoolExecutor(1) as pool:
        worker = pool.submit(resample)
        try:
            deadline = time.monotonic() + 30
            with pytest.raises(RuntimeError, match=IN_USE):
                while time.monotonic() < deadline and not worker.done():
                    method(resampler)
        finally:
            stop.set()
            worker.result()
    method(resampler)


def test_every_method_raises_inside_its_own_callback():
    methods = [
        lambda r: r.read(1),
        lambda r: r.reset(),
        lambda r: r.set_starting_ratio(1.0),
        lambda r: r.clone(),
    ]
    refused = [
        *methods,
        samplerate.CallbackResampler,
        lambda r: r.__exit__(None, None, None),
    ]
    checked = []

    def callback():
        if not checked:
            for method in refused:
                with pytest.raises(RuntimeError, match=IN_USE):
                    method(resampler)
                checked.append(method)
        return np.ones(256, np.float32)

    resampler = samplerate.CallbackResampler(callback, 1.0, "linear")
    resampler.read(10)
    assert checked == refused
    for method in methods:
        method(resampler)


def test_an_error_gives_the_resampler_back():
    def callback():
        raise ValueError("from the callback")

    reader = samplerate.CallbackResampler(callback, 1.0, "linear")
    for _ in range(2):
        with pytest.raises(ValueError, match="from the callback"):
            reader.read(10)

    resampler = samplerate.Resampler("linear", 1)
    mono = np.zeros(10, np.float32)
    with pytest.raises(ValueError, match="channels"):
        resampler.process(np.zeros((10, 3), np.float32), 1.0)
    with pytest.raises(samplerate.ResamplingError):
        resampler.process(mono, float("nan"))
    resampler.process(mono, 1.0)


def test_clone_while_another_thread_reads():
    # Without the guard this crashes free-threaded Python, but seldom on one or
    # two cores: after a change to CallbackResampler use ThreadSanitizer too.
    def callback():
        # A new, short buffer each time: one read frees many of them while
        # other threads clone.
        return np.full(64, random.uniform(1.0, 2.0), np.float32)

    resampler = samplerate.CallbackResampler(callback, 1.0, "linear")

    def read():
        for _ in range(20000):
            unless_in_use(resampler.read, 900, release_gil=True)

    def clone():
        for _ in range(20000):
            copy = unless_in_use(resampler.clone)
            if copy is not None:
                samples = copy.read(64)
                assert np.all((samples >= 1.0) & (samples <= 2.0)), samples

    run_in_threads(*[read] * 3, *[clone] * 5)


def test_ratio_changes_while_another_thread_reads():
    resampler = samplerate.CallbackResampler(
        lambda: np.zeros(700, np.float32), 1.0, "linear"
    )
    ratios = (0.5, 1.5, float("nan"))

    def write():
        for i in range(30000):
            resampler.ratio = ratios[i % 3]

    def read():
        for _ in range(500):
            try:
                unless_in_use(resampler.read, 1000, release_gil=True)
            except samplerate.ResamplingError:
                pass
            ratio = resampler.ratio
            assert np.isnan(ratio) or ratio in (0.5, 1.0, 1.5), ratio

    run_in_threads(write, write, read, read, read)


def test_a_resampler_for_each_thread_gives_the_same_samples():
    signal = np.sin(np.arange(30 * 800, dtype=np.float32) / 7)

    def convert():
        resampler = samplerate.Resampler("sinc_fastest", 1)
        return np.concatenate(
            [resampler.process(chunk, 0.625) for chunk in np.split(signal, 30)]
        )

    alone = convert()

    def compare():
        assert np.array_equal(convert(), alone)

    run_in_threads(*[compare] * 8)

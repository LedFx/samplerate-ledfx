"""Tests that need no NumPy, so they also run where NumPy has no wheel."""

import importlib.util
import os
import subprocess
import sys
import sysconfig
import threading
from concurrent.futures import ThreadPoolExecutor

import samplerate


def test_import_leaves_the_gil_off(tmp_path):
    code = (
        "import sys, samplerate\n"
        "print(getattr(sys, '_is_gil_enabled', lambda: True)())\n"
    )
    # PYTHON_GIL would decide this in place of the module.
    env = {name: value for name, value in os.environ.items() if name != "PYTHON_GIL"}
    child = subprocess.run(
        [sys.executable, "-W", "error", "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert child.returncode == 0, child.stderr
    expected = "False" if sysconfig.get_config_var("Py_GIL_DISABLED") else "True"
    assert child.stdout.strip() == expected, child.stderr


def test_create_and_clone_in_threads():
    class Subclass(samplerate.Resampler):
        pass

    # A CallbackResampler makes a NumPy array even before its first read.
    has_numpy = importlib.util.find_spec("numpy") is not None
    threads = 8
    barrier = threading.Barrier(threads)

    def work():
        barrier.wait()
        for i in range(200):
            resampler = samplerate.Resampler("linear", 2)
            assert resampler.clone().channels == 2
            resampler.set_ratio(0.5)
            resampler.reset()
            assert Subclass("linear", 2).clone().channels == 2
            assert samplerate.ConverterType(i % 5).name
            if has_numpy:
                reader = samplerate.CallbackResampler(lambda: None, 1.0, "linear", 2)
                with reader:
                    assert reader.clone().channels == 2

    with ThreadPoolExecutor(threads) as pool:
        for future in [pool.submit(work) for _ in range(threads)]:
            future.result()

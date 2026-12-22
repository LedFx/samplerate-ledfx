"""The mono sinc converters' cached coefficient rows (external/patches/0002).

The stereo converter still computes every coefficient for every sample, so it
is the reference for the mono one.
"""

import numpy as np
import pytest

import samplerate

SINC = ("sinc_fastest", "sinc_medium", "sinc_best")
# Float rounding only: about -120 dB of the full-scale input.
ATOL = 2e-6


def assert_same(mono, stereo, block, ratio, end_of_input=False):
    out = mono.process(block, ratio, end_of_input)
    reference = stereo.process(np.column_stack((block, block)), ratio, end_of_input)
    # The flushed end can differ by a frame between channel counts
    # (libsamplerate#206).
    assert abs(len(out) - len(reference)) <= int(end_of_input)
    n = min(len(out), len(reference))
    np.testing.assert_allclose(out[:n], reference[:n, 0], rtol=0, atol=ATOL)
    return n


def noise(rng, frames):
    return rng.uniform(-1, 1, frames).astype(np.float32)


@pytest.mark.parametrize("converter", SINC)
@pytest.mark.parametrize(
    "frames",
    [
        800,  # 48 kHz in 1/60 s blocks, to 30 kHz
        735,  # 44.1 kHz
        1600,  # 48 kHz stereo, interleaved
        6400,  # 48 kHz 7.1, interleaved
        533,  # 32 kHz: 500 filter positions
        500,  # same rate
        250,  # up
        367,
        499.5,  # a ratio with a long period, which isn't cached in every converter
    ],
)
def test_blocks_match_the_stereo_converter(converter, frames):
    rng = np.random.default_rng(0)
    mono, stereo = samplerate.Resampler(converter), samplerate.Resampler(converter, 2)
    ratio = 500 / frames

    for _ in range(40):
        assert_same(mono, stereo, noise(rng, int(frames)), ratio)
    assert assert_same(mono, stereo, noise(rng, 64), ratio, end_of_input=True) > 0


def test_ratio_changes_match_the_stereo_converter():
    rng = np.random.default_rng(1)
    mono = samplerate.Resampler("sinc_fastest")
    stereo = samplerate.Resampler("sinc_fastest", 2)
    ratios = [0.625, 100 / 147, 1.0, 2.0, np.pi / 4, 0.625, 1 / 3, 1 / 256, 256.0]

    for ratio in ratios:
        # The first block glides to the new ratio, the rest hold it.
        for frames in (300, 1, 700, 64):
            assert_same(mono, stereo, noise(rng, frames), ratio)


def test_clone_and_reset_match_the_stereo_converter():
    rng = np.random.default_rng(2)
    mono = samplerate.Resampler("sinc_fastest")
    stereo = samplerate.Resampler("sinc_fastest", 2)
    for _ in range(5):
        assert_same(mono, stereo, noise(rng, 735), 500 / 735)

    # A clone goes on by itself, also once the original is gone.
    mono_clone, stereo_clone = mono.clone(), stereo.clone()
    mono.reset()
    stereo.reset()
    assert_same(mono, stereo, noise(rng, 735), 500 / 735)
    del mono
    for _ in range(5):
        assert_same(mono_clone, stereo_clone, noise(rng, 735), 500 / 735)


@pytest.mark.parametrize("converter", SINC)
def test_very_loud_input_stays_finite(converter):
    # Before it is scaled down, a sum at this ratio is 64 times the input.
    out = samplerate.resample(np.full(20000, 1e37, np.float32), 1 / 64, converter)
    np.testing.assert_allclose(out[150:-150], 1e37, rtol=1e-2)

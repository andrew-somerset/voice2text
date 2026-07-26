"""CI-safe tests for Recorder buffer logic.

sounddevice is stubbed out before import so these tests never touch PortAudio
(and never import-fail on Linux CI). Buffer behaviour is exercised by calling
_callback directly; no stream is ever opened.
"""

import sys
from unittest.mock import MagicMock

import numpy as np

sys.modules.setdefault("sounddevice", MagicMock())

from voice2text.recorder import Recorder  # noqa: E402


def _chunk(values: list[float]) -> np.ndarray:
    """Build a (N, 1) float32 block, as sounddevice delivers to the callback."""
    return np.asarray(values, dtype=np.float32).reshape(-1, 1)


def test_frames_discarded_when_not_recording() -> None:
    recorder = Recorder()
    recorder._callback(_chunk([0.1, 0.2]), 2, None, None)
    audio = recorder.take(0)
    assert audio.size == 0
    assert audio.dtype == np.float32


def test_take_returns_concatenation_in_order() -> None:
    recorder = Recorder()
    recorder.start()
    recorder._callback(_chunk([0.1, 0.2]), 2, None, None)
    recorder._callback(_chunk([0.3]), 1, None, None)
    recorder.stop()
    audio = recorder.take(0)
    assert audio.ndim == 1
    assert audio.dtype == np.float32
    np.testing.assert_allclose(audio, np.asarray([0.1, 0.2, 0.3], dtype=np.float32))


def test_take_clears_buffer() -> None:
    recorder = Recorder()
    recorder.start()
    recorder._callback(_chunk([0.5]), 1, None, None)
    recorder.stop()
    assert recorder.take(0).size == 1
    second = recorder.take(0)
    assert second.size == 0
    assert second.dtype == np.float32


def test_take_with_nothing_recorded_returns_empty_float32() -> None:
    audio = Recorder().take(0)
    assert isinstance(audio, np.ndarray)
    assert audio.ndim == 1
    assert audio.size == 0
    assert audio.dtype == np.float32


def test_stop_captures_exactly_one_trailing_block() -> None:
    """PortAudio delivers whole blocks, so the block in flight at key-release
    belongs to the utterance — but only that one."""
    recorder = Recorder(preroll_seconds=0.0)
    recorder.start()
    recorder._callback(_chunk([0.1]), 1, None, None)
    recorder.stop()
    recorder._callback(_chunk([0.9]), 1, None, None)  # in flight at release
    recorder._callback(_chunk([0.5]), 1, None, None)  # after; must be dropped
    np.testing.assert_allclose(recorder.take(0), np.asarray([0.1, 0.9], dtype=np.float32))


def test_start_does_not_replay_a_previous_utterance() -> None:
    recorder = Recorder(preroll_seconds=0.0)
    recorder.start()
    recorder._callback(_chunk([0.1]), 1, None, None)
    recorder.stop()
    recorder.take(0)  # worker collects it
    recorder.start()
    recorder._callback(_chunk([0.2]), 1, None, None)
    recorder.stop()
    np.testing.assert_allclose(recorder.take(0), np.asarray([0.2], dtype=np.float32))


def test_preroll_captures_audio_from_before_the_keypress() -> None:
    """People start talking a beat before the key registers; without pre-roll
    that first syllable is lost and looks like a transcription error."""
    recorder = Recorder(preroll_seconds=0.001)  # 16 samples at 16kHz
    for _ in range(4):
        recorder._callback(_chunk([0.4] * 8), 8, None, None)  # idle, pre-key
    recorder.start()
    recorder._callback(_chunk([0.9] * 8), 8, None, None)
    recorder.stop()
    audio = recorder.take(0)
    assert np.any(np.isclose(audio, 0.4)), "pre-key audio was not retained"
    assert np.any(np.isclose(audio, 0.9)), "post-key audio missing"


def test_preroll_ring_is_bounded() -> None:
    recorder = Recorder(preroll_seconds=0.001)  # 16 samples
    for _ in range(50):
        recorder._callback(_chunk([0.3] * 8), 8, None, None)
    recorder.start()
    recorder.stop()
    # Bounded to roughly the configured window, not the whole idle session.
    assert recorder.take(0).size <= 32


def test_second_press_cannot_destroy_a_queued_utterance() -> None:
    """The worker collects audio asynchronously; a fast re-press must not eat it."""
    recorder = Recorder(preroll_seconds=0.0)
    recorder.start()
    recorder._callback(_chunk([0.1]), 1, None, None)
    recorder.stop()
    recorder.start()  # user presses again before the worker takes
    recorder._callback(_chunk([0.7]), 1, None, None)
    first = recorder.take(0)
    np.testing.assert_allclose(first, np.asarray([0.1], dtype=np.float32))

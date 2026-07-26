"""Tests for the audio conditioning chain.

Pure numpy — no mic, no model, no macOS. These cover the gate that stops
whisper being asked to transcribe silence, which is the root cause of
"[BLANK_AUDIO]" and stray "you" appearing in pasted text.
"""

from __future__ import annotations

import numpy as np
import pytest

from voice2text import config
from voice2text.audio import (
    dc_offset_removed,
    has_speech,
    normalize,
    pad_to_seconds,
    peak,
    prepare,
    trim_silence,
)

SR = config.SAMPLE_RATE


def _silence(seconds: float) -> np.ndarray:
    return np.zeros(int(seconds * SR), dtype=np.float32)


def _noise(seconds: float, level: float, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return (rng.standard_normal(int(seconds * SR)) * level).astype(np.float32)


def _speech_like(seconds: float, level: float = 0.3, seed: int = 1) -> np.ndarray:
    """Amplitude-modulated tone burst — syllable-rate energy, like speech."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(seconds * SR)) / SR
    envelope = 0.5 + 0.5 * np.sin(2 * np.pi * 4.0 * t)  # ~4 syllables/second
    carrier = rng.standard_normal(t.size)
    return (carrier * envelope * level).astype(np.float32)


class TestHasSpeech:
    """The gate that decides whether whisper runs at all."""

    def test_digital_silence_is_not_speech(self) -> None:
        assert not has_speech(_silence(1.5))

    def test_quiet_room_tone_is_not_speech(self) -> None:
        assert not has_speech(_noise(1.5, 0.002))

    def test_empty_is_not_speech(self) -> None:
        assert not has_speech(np.zeros(0, dtype=np.float32))

    def test_single_key_click_is_not_speech(self) -> None:
        """A mechanical Fn-key click is loud but ~20ms — far too brief."""
        clip = _silence(1.2)
        clip[1000:1320] = _noise(0.02, 0.4)[:320]
        assert not has_speech(clip)

    def test_speech_is_detected(self) -> None:
        assert has_speech(_speech_like(1.5))

    def test_quiet_speech_is_still_detected(self) -> None:
        """A soft talker must not be silently discarded."""
        assert has_speech(_speech_like(1.5, level=0.05))

    def test_dc_biased_silence_is_not_speech(self) -> None:
        """A DC offset raises RMS without any real signal present."""
        biased = _silence(1.5) + 0.05
        assert not has_speech(biased.astype(np.float32))


class TestNormalize:
    def test_boosts_quiet_audio(self) -> None:
        quiet = _speech_like(1.0, level=0.02)
        assert peak(normalize(quiet)) > peak(quiet)

    def test_respects_max_gain(self) -> None:
        """Near-silence must never be amplified into full-scale noise."""
        very_quiet = _noise(1.0, 0.004, seed=3)
        out = normalize(very_quiet)
        assert peak(out) <= peak(very_quiet) * config.NORMALIZE_MAX_GAIN + 1e-6

    def test_leaves_pure_silence_alone(self) -> None:
        sil = _silence(1.0)
        np.testing.assert_array_equal(normalize(sil), sil)

    def test_never_exceeds_unity(self) -> None:
        loud = (_speech_like(1.0, level=0.9) * 3).astype(np.float32)
        assert peak(normalize(loud)) <= 1.0


class TestTrimSilence:
    def test_trims_long_leading_and_trailing_silence(self) -> None:
        clip = np.concatenate([_silence(2.0), _speech_like(1.0), _silence(2.0)])
        trimmed = trim_silence(clip)
        assert trimmed.size < clip.size
        assert trimmed.size >= SR  # the speech itself survives

    def test_keeps_padding_around_speech(self) -> None:
        """Cutting hard to the first loud frame clips plosives."""
        clip = np.concatenate([_silence(1.0), _speech_like(1.0), _silence(1.0)])
        trimmed = trim_silence(clip, keep_padding_seconds=0.2)
        assert trimmed.size > SR

    def test_all_silence_is_returned_unchanged(self) -> None:
        sil = _silence(1.0)
        np.testing.assert_array_equal(trim_silence(sil), sil)

    def test_empty_input(self) -> None:
        assert trim_silence(np.zeros(0, dtype=np.float32)).size == 0


class TestPadToSeconds:
    def test_pads_to_target_length(self) -> None:
        out = pad_to_seconds(_speech_like(0.5), 1.1)
        assert out.size == pytest.approx(int(1.1 * SR), abs=1)

    def test_padding_is_not_digital_silence(self) -> None:
        """Exact zeros are what make whisper.cpp emit "[BLANK_AUDIO]"."""
        out = pad_to_seconds(_speech_like(0.5), 1.1)
        tail = out[int(0.5 * SR) :]
        assert np.any(tail != 0.0), "padding must be dithered, not zeros"

    def test_padding_is_quiet(self) -> None:
        out = pad_to_seconds(_speech_like(0.5, level=0.5), 1.1)
        tail = out[int(0.5 * SR) :]
        assert peak(tail) < 0.01

    def test_longer_audio_is_untouched(self) -> None:
        clip = _speech_like(2.0)
        np.testing.assert_array_equal(pad_to_seconds(clip, 1.1), clip)

    def test_pads_empty_input(self) -> None:
        assert pad_to_seconds(np.zeros(0, dtype=np.float32), 1.0).size == SR


class TestDcOffsetRemoved:
    def test_removes_bias(self) -> None:
        biased = (_speech_like(1.0) + 0.2).astype(np.float32)
        assert abs(float(np.mean(dc_offset_removed(biased)))) < 1e-6

    def test_empty_input(self) -> None:
        assert dc_offset_removed(np.zeros(0, dtype=np.float32)).size == 0


class TestPrepare:
    def test_returns_float32(self) -> None:
        assert prepare(_speech_like(1.0)).dtype == np.float32

    def test_speech_survives_the_chain(self) -> None:
        clip = np.concatenate([_silence(1.0), _speech_like(1.0, level=0.03), _silence(1.0)])
        out = prepare(clip)
        assert out.size > 0
        assert has_speech(out)

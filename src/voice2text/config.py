"""Configuration constants for voice2text."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

# Transcription. Override the model with VOICE2TEXT_MODEL or the --model CLI flag.
#
# Model choice is the single biggest accuracy lever. Measured on a 50-clip
# benchmark (10 dictation sentences x 5 simulated mic conditions), M4 Pro:
#
#   model                 WER     inference   noisy-room WER
#   small.en (was)        8.8%      149ms        24.0%
#   medium.en             5.5%      477ms        14.0%
#   large-v3-turbo-q5_0   4.1%      628ms         8.7%
#
# turbo-q5 more than halves the error rate and still lands inside the 700ms
# key-up -> paste budget. Drop to "medium.en" (or "small.en") on a slower Mac
# or if you want more latency headroom.
MODEL_NAME: str = os.environ.get("VOICE2TEXT_MODEL", "large-v3-turbo-q5_0")
LANGUAGE: str = "en"

# Decoding. Beam search beats greedy on the large models (4.6% -> 4.1% WER) for
# ~0ms extra on dictation-length audio, because whisper always encodes a fixed
# 30s window and the decoder is the cheap half. Set 0 to use greedy.
#
# NOTE: whisper.cpp selects beam search via the *sampling strategy* passed to
# the model constructor. Passing beam_search params to transcribe() alone
# silently leaves decoding on greedy.
BEAM_SIZE: int = int(os.environ.get("VOICE2TEXT_BEAM_SIZE", "5"))
BEAM_PATIENCE: float = 1.0

# Beam search cost grows with the number of decoded tokens, so a wide beam is
# nearly free on a short utterance and expensive on a long one. Measured on
# turbo-q5 (M4 Pro), key-up -> transcript:
#
#   audio   beam 5    beam 1
#     2s     602ms     585ms
#    10s     767ms     650ms
#    20s     938ms     734ms
#
# Taper the beam as the utterance grows so latency stays near the 700ms budget.
# Most dictation is short, so the full beam applies almost always. Entries are
# (max_seconds, beam_size), checked in order; anything longer uses the last.
BEAM_TAPER: tuple[tuple[float, int], ...] = ((6.0, 5), (12.0, 2), (float("inf"), 1))

# Hallucination guards. Whisper invents text when it is unsure — these make it
# bail out instead. A segment is discarded when its token entropy exceeds
# ENTROPY_THOLD (the signature of a repetition loop) or its average log
# probability falls below LOGPROB_THOLD (low confidence).
ENTROPY_THOLD: float = 2.8
LOGPROB_THOLD: float = -1.0
NO_SPEECH_THOLD: float = 0.6
# Temperature 0 = deterministic. Non-zero fallback re-rolls a failed decode with
# randomness, which trades a stall for a guess; for dictation, no text beats
# invented text.
TEMPERATURE: float = 0.0
# Do not carry context across utterances: each Fn press is an independent
# thought, and stale context makes whisper continue the *previous* sentence.
NO_CONTEXT: bool = True

# Audio capture. Whisper requires 16kHz mono float32 — record in that format
# from the start, never resample.
SAMPLE_RATE: int = 16_000
CHANNELS: int = 1
DTYPE: str = "float32"

# Pre-roll: keep this much continuously-buffered audio from *before* the Fn key
# went down. People start talking a beat before the key registers, and the
# clipped first word is otherwise blamed on the model. Costs one small ring
# buffer of memory and nothing in latency.
PREROLL_SECONDS: float = 0.4

# Trailing audio: after Fn is released, wait for one more audio block so the
# block in flight at key-release is not dropped along with the final consonant.
# Bounded hard — this sits directly on the key-up -> paste path. One block is
# 16-64ms depending on the device, so the typical wait is well under this.
TAIL_WAIT_SECONDS: float = 0.08

# Utterances shorter than this are accidental taps; whisper hallucinates on them.
MIN_UTTERANCE_SECONDS: float = 0.3

# --- Audio conditioning (see audio.py) ---
# Peak-normalize before inference. Biggest win on quiet speech (4.4% -> 3.0% WER).
NORMALIZE_AUDIO: bool = True
NORMALIZE_TARGET_PEAK: float = 0.95
# Ceiling on the boost, so a recording of near-silence is never amplified into
# full-scale noise (which whisper reliably hallucinates words from).
NORMALIZE_MAX_GAIN: float = 12.0
# Trim leading/trailing dead air; long silent tails invite hallucination.
TRIM_SILENCE: bool = True

# --- Voice activity detection ---
# Inference is skipped entirely when no speech is detected, so a stray Fn tap
# produces no text at all instead of "[BLANK_AUDIO]" or "you".
VAD_ENABLED: bool = os.environ.get("VOICE2TEXT_VAD", "1").lower() not in ("0", "false", "no", "")
# A frame counts as speech at this multiple of the estimated noise floor.
VAD_NOISE_MULTIPLIER: float = 3.0
# ...and must also clear this absolute RMS, so amplified room tone never passes.
VAD_ABSOLUTE_FLOOR: float = 0.004
# Total speech-like audio required to run inference at all. A mechanical key
# click is loud but lasts ~20ms, well under this.
VAD_MIN_SPEECH_SECONDS: float = 0.12
# Below this peak amplitude a clip is treated as pure silence.
SILENCE_PEAK_FLOOR: float = 0.003

# Transcription post-processing: strip spoken filler words from the result.
# Disable with VOICE2TEXT_REMOVE_FILLERS=0 or the --keep-fillers CLI flag.
REMOVE_FILLERS: bool = os.environ.get("VOICE2TEXT_REMOVE_FILLERS", "1").lower() not in (
    "0",
    "false",
    "no",
    "",
)
# Whole-word tokens removed when REMOVE_FILLERS is on. Kept conservative so real
# words are never dropped (e.g. "hmm"/"like"/"so" are intentionally excluded).
FILLER_WORDS: tuple[str, ...] = ("um", "umm", "uh", "uhh", "uhm", "erm", "er")

# Custom vocabulary + learned corrections store (JSON). Override the location
# with VOICE2TEXT_VOCAB. Terms bias transcription; substitutions are applied
# literally to the result.
_APP_SUPPORT: Path = Path.home() / "Library" / "Application Support" / "voice2text"
VOCAB_PATH: Path = Path(os.environ.get("VOICE2TEXT_VOCAB", str(_APP_SUPPORT / "vocabulary.json")))

# Automatically learn from in-place corrections (best-effort, via Accessibility).
# Disable with VOICE2TEXT_LEARN=0 or the --no-learn CLI flag.
LEARN_CORRECTIONS: bool = os.environ.get("VOICE2TEXT_LEARN", "1").lower() not in (
    "0",
    "false",
    "no",
    "",
)

# --- Correction-learning safety rails ---
# Auto-learning writes rules that rewrite every future transcript, so a single
# bad inference is not a one-off typo — it is a permanent corruption. These
# bounds exist because the first implementation taught itself
# "end" -> "Write a message" from a chat box that had reverted to its
# placeholder after the message was sent.
#
# Only consider an edit a correction if it happened within this window. A
# snapshot left pending for hours is comparing against a field the user has
# since navigated away from.
CORRECTION_MAX_AGE_SECONDS: float = 180.0
# The edited field must still contain this fraction of what we pasted. A field
# that was cleared, sent, or replaced wholesale fails this and is ignored.
CORRECTION_MIN_RETAINED_RATIO: float = 0.5
# Never learn a substitution whose replacement is more than this many times the
# length of the original — real corrections are similar-length words.
CORRECTION_MAX_LENGTH_RATIO: float = 3.0
# Substitutions matching a very short/common word are too dangerous to apply
# globally; require at least this many characters on the "wrong" side.
CORRECTION_MIN_TRIGGER_CHARS: int = 4
# Common English words are never learned as substitution triggers, no matter
# what the diff says — rewriting "end" everywhere is worse than any fix.
CORRECTION_STOPWORDS: frozenset[str] = frozenset(
    """
    a about after all also an and any are as at back be because been before but by call can come
    could day did do down each even find first for from get give go good great has have he her
    here him his how i if in into is it its just know like look make man many me more most my new
    no not now of on one only or other our out over people say see she so some take tell than that
    the their them then there these they thing think this those time to two up us use very want was
    way we well what when where which who will with work would year you your end hello write
    message new open close send start stop yes okay ok thanks thank please sure right left
    """.split()
)

# Confirmation-style toast shown after each dictation (bottom-center, auto-fades).
# "learning": only when a correction is learned (default) — this is the popup
#             that tells you the app picked something up.
# "always":   also confirm every paste.
# "never":    silent.
TOAST_MODE: str = os.environ.get("VOICE2TEXT_TOAST", "learning")
TOAST_MODES: tuple[str, ...] = ("learning", "always", "never")
TOAST_SECONDS: float = 3.0

# kCGEventFlagMaskSecondaryFn — the Fn key bit in CGEvent flags.
FN_FLAG_MASK: int = 0x800000

# Pasting: clipboard write -> synthetic Cmd+V, and Cmd+V -> restore old clipboard.
PASTE_DELAY_SECONDS: float = 0.05
CLIPBOARD_RESTORE_DELAY_SECONDS: float = 0.3

# UI: the "copy the text" fallback window.
#   "on-failure" (default): show it only when a paste is blocked (e.g. macOS
#                           Secure Keyboard Entry is on), so it feels like a
#                           silent-paste dictation tool the rest of the time.
#   "always":               show it after every dictation.
#   "never":                never show it.
# Override with VOICE2TEXT_RESULT_WINDOW or the --show-result-window CLI flag.
RESULT_WINDOW_MODE: str = os.environ.get("VOICE2TEXT_RESULT_WINDOW", "on-failure")
RESULT_WINDOW_MODES: tuple[str, ...] = ("on-failure", "always", "never")
# Seconds the fallback window lingers before auto-closing (0 = until dismissed).
RESULT_WINDOW_LINGER_SECONDS: float = 12.0

# Listening indicator (Wispr-Flow-style pill) geometry, in points.
INDICATOR_WIDTH: int = 144
INDICATOR_HEIGHT: int = 38
INDICATOR_BOTTOM_MARGIN: int = 56  # distance from the screen's bottom edge


def performance_core_count() -> int:
    """Number of performance cores (Apple Silicon) — used for whisper n_threads."""
    try:
        out = subprocess.run(
            ["sysctl", "-n", "hw.perflevel0.physicalcpu"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        return max(1, int(out))
    except (OSError, subprocess.CalledProcessError, ValueError):
        return max(1, (os.cpu_count() or 4) // 2)

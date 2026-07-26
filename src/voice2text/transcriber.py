"""pywhispercpp wrapper: model loaded once at startup, warmed up, junk rejected.

The heavy import (pywhispercpp) happens lazily inside ``Transcriber.__init__``
so the pure helpers here (``too_short``, ``clean_text``, ``load_wav``) work on
machines without pywhispercpp installed (e.g. Linux CI).
"""

from __future__ import annotations

import inspect
import logging
import re
import string
import time
import wave
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import numpy as np

from voice2text import audio as audio_utils
from voice2text import config

logger = logging.getLogger(__name__)

# whisper.cpp misbehaves on sub-1s input; pad shorter utterances up to this
# length before inference (with dither, not zeros — see audio.pad_to_seconds).
_MIN_INFERENCE_SECONDS: float = 1.1

# A transcript containing nothing but these characters is a hallucination
# artifact (whisper emits "...", "…" etc. on silence) and gets discarded.
_JUNK_CHARS: frozenset[str] = frozenset(string.punctuation + string.whitespace + "…")

# Bracketed/parenthesised/asterisked spans, e.g. "[BLANK_AUDIO]", "(click)",
# "*sighs*". Whisper uses these to annotate sound events, never to transcribe
# speech — nobody dictates a literal "[" without saying "open bracket".
_ANNOTATION_SPAN = re.compile(r"[\[(\*][^\[\]()\*]{0,40}[\])\*]")

# Words that make a bracketed span an obvious non-speech annotation. Kept
# alongside the "all caps" rule so both "[BLANK_AUDIO]" and "(clicking)" go.
_NON_SPEECH_WORDS: frozenset[str] = frozenset(
    """
    blank_audio blank audio silence silent no_speech nospeech speech inaudible unintelligible
    click clicks clicking clack tap tapping typing keyboard keystrokes mouse
    music musical singing song humming hum beep beeping buzzer buzzing ringing ring
    laughter laughs laughing chuckles giggles applause clapping cheering
    noise static background wind breathing breath sighs sigh sniffs coughs cough throat
    pause silence_ end_of_audio footsteps door phone notification chime
    """.split()
)

# Whole transcripts that are pure hallucination. Whisper produces these from
# silence and near-silence with high confidence; they are the model's YouTube
# training data bleeding through. Only dropped when they are the ENTIRE output,
# so a genuine "thank you" inside a sentence survives.
_HALLUCINATION_TRANSCRIPTS: frozenset[str] = frozenset(
    """
    you
    thank you
    thank you.
    thanks
    thank you very much
    thank you for watching
    thanks for watching
    thanks for watching!
    please subscribe
    subscribe to my channel
    bye
    bye.
    bye bye
    okay
    oh
    so
    the
    yeah
    hmm
    mm
    mhm
    uh
    um
    .
    silence
    end of audio
    transcription by castingwords
    subtitles by the amara.org community
    """.strip().splitlines()
)
_HALLUCINATION_TRANSCRIPTS = frozenset(s.strip().lower() for s in _HALLUCINATION_TRANSCRIPTS if s)


def beam_for(seconds: float, max_beam: int = config.BEAM_SIZE) -> int:
    """Beam width to use for an utterance of ``seconds``.

    Beam search cost scales with the number of decoded tokens, so a wide beam
    is nearly free on a short utterance and expensive on a long one. Measured
    on turbo-q5 (M4 Pro), a fixed beam of 5 ran 602ms at 2s but 938ms at 20s —
    well past the 700ms budget. Tapering holds the whole range near 600-735ms
    while keeping the widest beam for short utterances, which is where nearly
    all dictation lands.

    Never exceeds ``max_beam``, so ``--beam-size 1`` stays greedy throughout.
    """
    for max_seconds, beam in config.BEAM_TAPER:
        if seconds <= max_seconds:
            return max(1, min(max_beam, beam))
    return 1


def too_short(audio: np.ndarray, samplerate: int = config.SAMPLE_RATE) -> bool:
    """True if the utterance is below the accidental-tap threshold.

    Whisper hallucinates on near-empty audio ("Thank you." on silence is the
    classic failure), so callers must drop these instead of transcribing.
    """
    return audio.size < config.MIN_UTTERANCE_SECONDS * samplerate


def _is_non_speech_annotation(span: str) -> bool:
    """True if a bracketed span is a sound-event annotation, not dictated text."""
    inner = span.strip("[]()*").strip()
    if not inner:
        return True
    # "[BLANK_AUDIO]", "[MUSIC PLAYING]" — whisper shouts its annotations.
    letters = [c for c in inner if c.isalpha()]
    if letters and all(c.isupper() for c in letters):
        return True
    words = re.split(r"[\s_]+", inner.lower())
    return any(w in _NON_SPEECH_WORDS for w in words if w)


def strip_annotations(text: str) -> str:
    """Remove whisper's non-speech annotations from a transcript.

    ``[BLANK_AUDIO]`` on a mistimed key tap and ``(click)`` on the sound of the
    Fn key itself are the two artifacts that most visibly leak into pasted
    text. A span is removed when it reads as a sound-event annotation, or when
    it is the entire transcript (in which case there is no speech to keep).
    """
    if not text or not any(ch in text for ch in "[(*"):
        return text

    whole = text.strip()
    if _ANNOTATION_SPAN.fullmatch(whole):
        return ""

    def _replace(match: re.Match[str]) -> str:
        span = match.group(0)
        return "" if _is_non_speech_annotation(span) else span

    out = _ANNOTATION_SPAN.sub(_replace, text)
    return re.sub(r"\s{2,}", " ", out).strip()


def is_hallucination(text: str) -> bool:
    """True if the whole transcript is a known silence-hallucination phrase."""
    stripped = text.strip().lower()
    if not stripped:
        return False
    # Compare with and without trailing punctuation so "You." matches "you".
    bare = stripped.strip(string.punctuation + string.whitespace + "…")
    return stripped in _HALLUCINATION_TRANSCRIPTS or bare in _HALLUCINATION_TRANSCRIPTS


def clean_text(raw: str) -> str:
    """Strip annotations and whitespace; return "" if nothing real remains.

    The order matters: annotations come off first, so "[BLANK_AUDIO]" collapses
    to "" rather than being treated as legitimate text that merely contains
    punctuation.
    """
    text = strip_annotations(raw).strip()
    if not text or all(ch in _JUNK_CHARS for ch in text):
        return ""
    if is_hallucination(text):
        logger.debug("discarded known hallucination transcript %r", text)
        return ""
    return text


# Characters stripped from a token's edges before comparing it to a filler word,
# so "Um," / "uh." / "um…" all match.
_TOKEN_EDGE = string.punctuation + string.whitespace + "…—"


def remove_fillers(text: str, fillers: Iterable[str] = config.FILLER_WORDS) -> str:
    """Drop spoken filler words ("um", "uh", ...) as whole tokens.

    A token matches if it equals a filler once its surrounding punctuation is
    stripped, so the token's trailing comma/period goes with it (no stray
    punctuation left behind). The result is re-capitalized and tidied.
    """
    fset = {f.lower() for f in fillers}
    if not text or not fset:
        return text
    kept = [tok for tok in text.split() if tok.strip(_TOKEN_EDGE).lower() not in fset]
    out = " ".join(kept).strip()
    out = out.lstrip(_TOKEN_EDGE).strip()  # drop punctuation orphaned at the start
    if out:
        out = out[0].upper() + out[1:]
    return out


def load_wav(path: str | Path) -> np.ndarray:
    """Load a 16kHz 16-bit PCM wav as mono float32 in [-1, 1].

    This is whisper's exact input contract — files at any other sample rate are
    rejected rather than resampled.
    """
    with wave.open(str(path), "rb") as wf:
        if wf.getframerate() != config.SAMPLE_RATE:
            raise ValueError(
                f"{path}: sample rate is {wf.getframerate()}Hz but whisper needs "
                f"{config.SAMPLE_RATE}Hz — re-record or resample the file first"
            )
        if wf.getsampwidth() != 2:
            raise ValueError(f"{path}: expected 16-bit PCM, got {wf.getsampwidth() * 8}-bit")
        frames = wf.readframes(wf.getnframes())
        channels = wf.getnchannels()
    audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1)
    return audio


class Transcriber:
    """whisper.cpp transcription with the model loaded once and kept resident.

    Per-utterance model loading costs 1-2s and destroys the latency budget, so
    construction is expensive (load + Metal warmup) and ``transcribe`` is cheap.
    """

    def __init__(
        self,
        model_name: str = config.MODEL_NAME,
        remove_fillers_enabled: bool = config.REMOVE_FILLERS,
        beam_size: int = config.BEAM_SIZE,
    ) -> None:
        self._remove_fillers = remove_fillers_enabled
        self._beam_size = beam_size
        # Lazy import: module import must succeed without pywhispercpp.
        from pywhispercpp.model import Model

        kwargs: dict[str, Any] = {
            "language": config.LANGUAGE,
            "n_threads": config.performance_core_count(),
            "print_realtime": False,
            "print_progress": False,
        }
        # Beam search is chosen by the CONSTRUCTOR's sampling strategy
        # (0 = greedy, 1 = beam search) — passing beam_search params to
        # transcribe() alone leaves decoding greedy and changes nothing.
        if beam_size > 1:
            kwargs["params_sampling_strategy"] = 1
        # Silence whisper.cpp's C++ log chatter where the binding supports it;
        # older pywhispercpp versions lack the parameter.
        if "redirect_whispercpp_logs_to" in inspect.signature(Model.__init__).parameters:
            kwargs["redirect_whispercpp_logs_to"] = None

        start = time.perf_counter()
        try:
            self._model = Model(model_name, **kwargs)
        except TypeError:
            # Defensive fallback if the signature check was fooled (e.g. the
            # binding routes unknown kwargs into whisper params).
            kwargs.pop("redirect_whispercpp_logs_to", None)
            self._model = Model(model_name, **kwargs)
        loaded = time.perf_counter()

        self._decode_params = self._build_decode_params()

        # First Metal inference pays ~1s of kernel compilation — eat that cost
        # now, not on the user's first real utterance. Warm up on faint noise
        # rather than digital zeros so this dry run exercises the same path a
        # real utterance takes.
        warm = audio_utils.pad_to_seconds(np.zeros(0, dtype=np.float32), 1.0)
        self._model.transcribe(warm, **self._decode_params)
        warmed = time.perf_counter()

        logger.info(
            "model %s loaded in %.0f ms, warmup inference %.0f ms (%s decoding)",
            model_name,
            (loaded - start) * 1000,
            (warmed - loaded) * 1000,
            f"beam search, size {beam_size}" if beam_size > 1 else "greedy",
        )

    def _build_decode_params(self) -> dict[str, Any]:
        """Per-call whisper params: hallucination guards plus beam settings.

        Params are probed against the installed pywhispercpp rather than
        assumed — the binding raises on unknown keys and the set has changed
        across versions.
        """
        candidate: dict[str, Any] = {
            "entropy_thold": config.ENTROPY_THOLD,
            "logprob_thold": config.LOGPROB_THOLD,
            "no_speech_thold": config.NO_SPEECH_THOLD,
            "temperature": config.TEMPERATURE,
            "no_context": config.NO_CONTEXT,
            "suppress_blank": True,
        }
        if self._beam_size > 1:
            candidate["beam_search"] = {
                "beam_size": self._beam_size,
                "patience": config.BEAM_PATIENCE,
            }
        self._beam_supported = True

        try:
            from pywhispercpp.constants import PARAMS_SCHEMA
        except ImportError:
            return candidate

        supported = {k: v for k, v in candidate.items() if k in PARAMS_SCHEMA}
        dropped = sorted(set(candidate) - set(supported))
        if dropped:
            logger.debug("whisper params unsupported by this binding, skipped: %s", dropped)
        self._beam_supported = "beam_search" in supported
        return supported

    def _beam_for(self, seconds: float) -> int:
        """Beam width for an utterance of this length, capped by the config."""
        return beam_for(seconds, self._beam_size)

    def transcribe(self, audio: np.ndarray, initial_prompt: str = "") -> str:
        """Transcribe 16kHz mono float32 audio in [-1, 1].

        ``initial_prompt`` biases whisper toward custom vocabulary (software
        names, jargon); the caller builds it so this module stays decoupled
        from the vocabulary store. Returns "" for too-short or junk utterances.
        """
        raw_seconds = audio.size / config.SAMPLE_RATE
        if too_short(audio):
            logger.debug(
                "dropped %.2fs utterance (below %.2fs threshold)",
                raw_seconds,
                config.MIN_UTTERANCE_SECONDS,
            )
            return ""

        # Gate on actual speech BEFORE inference. This is what stops a stray Fn
        # tap from producing "[BLANK_AUDIO]" or "you": whisper is never asked.
        # It also saves the full inference cost on non-utterances.
        if config.VAD_ENABLED and not audio_utils.has_speech(audio):
            logger.debug("dropped %.2fs utterance: no speech detected", raw_seconds)
            return ""

        audio = audio_utils.prepare(audio)
        audio = audio_utils.pad_to_seconds(audio, _MIN_INFERENCE_SECONDS)

        start = time.perf_counter()
        kwargs = dict(self._decode_params)
        if initial_prompt:
            kwargs["initial_prompt"] = initial_prompt
        if self._beam_supported:
            beam = self._beam_for(audio.size / config.SAMPLE_RATE)
            kwargs["beam_search"] = {"beam_size": beam, "patience": config.BEAM_PATIENCE}
        segments = self._model.transcribe(audio, **kwargs)
        elapsed_ms = (time.perf_counter() - start) * 1000
        text = " ".join(segment.text.strip() for segment in segments)
        if self._remove_fillers:
            text = remove_fillers(text)
        text = clean_text(text)
        logger.debug(
            "transcribed %.2fs of audio in %.0f ms: %r",
            audio.size / config.SAMPLE_RATE,
            elapsed_ms,
            text,
        )
        return text


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    if len(sys.argv) != 2:
        print("usage: python -m voice2text.transcriber <path/to/16khz-mono.wav>", file=sys.stderr)
        raise SystemExit(2)

    try:
        wav_audio = load_wav(sys.argv[1])
    except (OSError, ValueError, wave.Error, EOFError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    print(f"loading model {config.MODEL_NAME!r} (load + warmup, see log line)...")
    transcriber = Transcriber()

    t0 = time.perf_counter()
    transcript = transcriber.transcribe(wav_audio)
    inference_ms = (time.perf_counter() - t0) * 1000

    duration = wav_audio.size / config.SAMPLE_RATE
    print(f"transcript: {transcript!r}")
    print(f"inference: {inference_ms:.0f} ms for {duration:.2f}s of audio")

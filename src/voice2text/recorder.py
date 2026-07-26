"""Microphone capture into a thread-safe buffer.

The sounddevice stream is opened once and stays open for the app's lifetime —
opening a stream on key-down costs 100-300ms and clips the first word.
Recording toggles a flag; frames arriving while the flag is clear are discarded.

Frames are additionally kept in a small **pre-roll** ring buffer even while
idle. People reliably start speaking a fraction of a second before the Fn key
registers, and the resulting clipped first word looks like a transcription
error rather than a capture one. On ``start()`` the pre-roll is prepended to
the recording, so the utterance begins slightly *before* the keypress.
"""

from __future__ import annotations

import logging
import threading
from collections import deque

import numpy as np
import sounddevice as sd

from voice2text import config

logger = logging.getLogger(__name__)


class Recorder:
    """Always-open mic stream with flag-gated buffering and a pre-roll ring.

    start()/stop() are near-instant (called from the event-tap callback path);
    take() is called from the worker thread; _callback runs on sounddevice's
    own audio thread.
    """

    def __init__(
        self,
        samplerate: int = config.SAMPLE_RATE,
        channels: int = config.CHANNELS,
        preroll_seconds: float = config.PREROLL_SECONDS,
    ) -> None:
        self._samplerate = samplerate
        self._channels = channels
        self._stream: sd.InputStream | None = None
        self._lock = threading.Lock()
        self._chunks: list[np.ndarray] = []
        self._recording = False
        # Pre-roll ring: always-on, bounded by total sample count rather than
        # chunk count, because block size varies by device.
        self._preroll_samples = max(0, int(preroll_seconds * samplerate))
        self._preroll: deque[np.ndarray] = deque()
        self._preroll_len = 0
        # Utterances closed by stop() and not yet taken by the worker.
        self._completed: deque[list[np.ndarray]] = deque()
        # Set once the post-stop block has landed, so take() knows to stop waiting.
        self._want_tail = False
        self._tail_landed = threading.Event()
        # Most recent input peak amplitude (0..1); read by the UI for a live
        # waveform. Plain float assignment is atomic in CPython, so no lock.
        self._level = 0.0

    def open(self) -> None:
        """Create and start the permanent input stream. Idempotent."""
        if self._stream is not None:
            return
        self._stream = sd.InputStream(
            samplerate=self._samplerate,
            channels=self._channels,
            dtype=config.DTYPE,
            callback=self._callback,
        )
        self._stream.start()
        logger.info("audio stream open (%d Hz, %d ch)", self._samplerate, self._channels)

    def start(self) -> None:
        """Begin capturing, seeded with the pre-roll. Near-instant.

        The buffer starts as a copy of the last ``PREROLL_SECONDS`` of audio
        that arrived *before* this call, so a word already in flight when the
        key went down is still captured.
        """
        with self._lock:
            self._chunks = list(self._preroll)
            self._recording = True
        self._level = 0.0

    def stop(self) -> None:
        """Stop capturing and hand the utterance off for take(). Near-instant.

        The captured chunks are moved to a completed-utterance slot rather than
        left in the live buffer, so pressing Fn again before the worker has
        picked this one up cannot destroy it.
        """
        self._tail_landed.clear()
        with self._lock:
            self._recording = False
            if self._chunks:
                self._completed.append(self._chunks)
                self._want_tail = True
            self._chunks = []
        self._level = 0.0

    def level(self) -> float:
        """Most recent input peak amplitude (0..1) while recording, else 0."""
        return self._level

    def take(self, wait_for_tail: float = config.TAIL_WAIT_SECONDS) -> np.ndarray:
        """Return the oldest completed utterance as one 1-D float32 array.

        Briefly waits for the audio block that was in flight when ``stop()``
        ran, so the last consonant is not clipped. Falls back to the live
        buffer if ``stop()`` has not run yet.
        """
        if wait_for_tail > 0 and self._want_tail:
            self._tail_landed.wait(timeout=wait_for_tail)
        with self._lock:
            self._want_tail = False
            if self._completed:
                chunks = self._completed.popleft()
            else:
                chunks = self._chunks
                self._chunks = []
        if not chunks:
            return np.empty(0, dtype=np.float32)
        return np.concatenate(chunks).astype(np.float32, copy=False)

    def close(self) -> None:
        """Stop and close the stream. Idempotent."""
        self._recording = False
        if self._stream is None:
            return
        try:
            self._stream.stop()
            self._stream.close()
        finally:
            self._stream = None
        logger.info("audio stream closed")

    def _callback(
        self,
        indata: np.ndarray,
        frames: int,
        time_info: object,
        status: sd.CallbackFlags | None,
    ) -> None:
        """sounddevice callback — runs on the audio thread."""
        if status:
            logger.warning("audio stream status: %s", status)
        chunk = indata[:, 0].copy()
        recording = self._recording
        if recording:
            # Cheap level meter for the live waveform UI (peak of this block).
            self._level = float(np.abs(chunk).max()) if chunk.size else 0.0
        with self._lock:
            if self._recording:
                self._chunks.append(chunk)
            elif self._want_tail and self._completed:
                # Exactly one block: the one that was mid-flight at key-release.
                self._completed[-1].append(chunk)
                self._want_tail = False
                self._tail_landed.set()
            # Keep filling the pre-roll ring whether or not we are recording:
            # it must already hold audio at the instant start() is called.
            if self._preroll_samples:
                self._preroll.append(chunk)
                self._preroll_len += chunk.size
                while self._preroll_len - len(self._preroll[0]) >= self._preroll_samples:
                    self._preroll_len -= len(self._preroll.popleft())


if __name__ == "__main__":
    import sys
    import time
    import wave

    logging.basicConfig(level=logging.INFO)
    out_path = sys.argv[1] if len(sys.argv) > 1 else "recording.wav"

    recorder = Recorder()
    recorder.open()
    print("Recording 3 seconds...")
    recorder.start()
    time.sleep(3)
    recorder.stop()
    audio = recorder.take()

    duration = audio.size / config.SAMPLE_RATE
    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    print(f"Captured {duration:.2f}s, peak amplitude {peak:.3f}")

    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype(np.int16)
    with wave.open(out_path, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)  # 16-bit PCM
        wav_file.setframerate(config.SAMPLE_RATE)
        wav_file.writeframes(pcm.tobytes())

    recorder.close()
    print(f"Saved to {out_path}")
    print(f"play it back with: afplay {out_path} — verify the first word is not clipped.")

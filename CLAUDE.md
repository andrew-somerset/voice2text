# CLAUDE.md — voice2text

Local push-to-talk dictation for macOS (a self-built Wispr Flow). Hold the **Fn key**, speak, release — the transcript is pasted into whatever app has focus. Runs entirely on-device using whisper.cpp on Apple Silicon. Target latency from key-release to pasted text: **under 700ms**.

## Project status

All milestones built and working. Current focus is transcription quality (closing the gap with Wispr Flow), not new features.

**Accuracy is measured, not guessed.** There is a WER benchmark approach that must be used before changing anything that touches decoding: synthesize ground-truth sentences with macOS `say`, degrade them across several simulated mic conditions (SNR, gain, reverb, clipping), and score word error rate. Clean TTS audio is *too easy* to discriminate configs — everything scores ~3% and differences are noise. The harsh conditions are what separate models.

Measured on M4 Pro, 50 clips (10 sentences × 5 conditions):

| config | WER | inference | noisy-room WER |
| --- | --- | --- | --- |
| `small.en`, greedy (the old default) | 8.8% | 149ms | 24.0% |
| `medium.en` | 5.5% | 477ms | 14.0% |
| `large-v3-turbo-q5_0` + beam 5 + normalize | **4.1%** | 628ms | **8.7%** |

Two things that sound like good ideas and are not, both verified by measurement:

- **Reducing `audio_ctx`** to match a short utterance (the obvious fix for whisper always encoding a fixed 30s window) destroys accuracy — 44% WER — and triggers repetition loops that make it *slower*, not faster. Do not reintroduce it.
- **Beam search on `small.en`** slightly *hurts* (8.8% → 9.3%). It only pays off on the large models.

Latency scales with utterance length, and not uniformly — turbo's shallow decoder holds up far better than `medium.en`, which is *slower than turbo* past ~10s despite being the smaller model:

| audio | turbo-q5 beam5 | turbo-q5 greedy | medium.en beam5 | small.en greedy |
| --- | --- | --- | --- | --- |
| 2s | 602ms | 585ms | 449ms | 143ms |
| 10s | 767ms | 650ms | 855ms | 254ms |
| 20s | 939ms | 717ms | 1332ms | 387ms |

Hence `transcriber.beam_for()`: the beam tapers as the utterance grows (`config.BEAM_TAPER`), holding key-up → transcript to ~600–735ms across 2–20s instead of 602–938ms. Beam width **is** settable per call even though the sampling *strategy* is fixed at construction.

## Tech stack

- **Python 3.11+** — all application code. Do NOT suggest rewriting in C++/Rust/Swift; the heavy lifting is already native (whisper.cpp is C++). Python is glue only.
- **pywhispercpp** — Python bindings for whisper.cpp with Metal (GPU) support. This is the transcription engine.
- **pyobjc** (Quartz / AppKit frameworks) — Fn key event tap and synthetic Cmd+V keystroke.
- **sounddevice** — microphone capture.
- **uv** for dependency management (`uv sync`, `uv run`). Keep deps in `pyproject.toml`.
- Whisper model: **large-v3-turbo-q5_0** by default (see the table above). Model name must be a config constant, not hardcoded inline.

## Repo layout

```
voice2text/
├── CLAUDE.md
├── pyproject.toml
├── README.md            # setup + permissions instructions for humans
├── src/voice2text/
│   ├── __init__.py
│   ├── main.py          # entry point, wires components, owns threads
│   ├── hotkey.py        # Quartz event tap for Fn key down/up + Fn-setting check
│   ├── recorder.py      # sounddevice mic capture, pre-roll ring, utterance handoff
│   ├── audio.py         # pure-numpy VAD / normalize / trim / pad (no macOS deps)
│   ├── transcriber.py   # pywhispercpp wrapper, model loaded once, artifact filter
│   ├── vocabulary.py    # custom terms + learned substitutions, with safety rails
│   ├── corrections.py   # detect in-place user edits via Accessibility
│   ├── overlay.py       # listening pill, result window, learning toast
│   ├── paster.py        # clipboard write + synthetic Cmd+V
│   └── config.py        # model name, sample rate, hotkey, constants
└── tests/
    ├── test_transcriber.py     # transcribe a fixture wav, assert text
    ├── test_audio.py           # VAD / normalize / trim / pad
    ├── test_artifacts.py       # [BLANK_AUDIO] and friends never reach the paste
    ├── test_learning_safety.py # the substitution-poisoning regression suite
    ├── test_recorder.py
    └── fixtures/hello.wav      # short known-content recording
```

## Architecture

One long-running process, three concerns, strict data flow:

```
Fn down ──▶ recorder.start()
Fn up   ──▶ recorder.stop() ──▶ audio buffer (16kHz mono float32 numpy)
        ──▶ transcriber.transcribe(buffer) ──▶ text
        ──▶ paster.paste(text)  # clipboard + synthetic Cmd+V
```

Threading model (important — get this right):

- **Main thread**: runs the Quartz event tap run loop (`CFRunLoopRun`). The tap callback must return in microseconds — it only flips a flag / signals a queue. **Never do audio processing or inference in the tap callback**; macOS silently disables event taps whose callbacks are slow (`kCGEventTapDisabledByTimeout`). Handle that event type by re-enabling the tap.
- **Audio**: sounddevice's own callback thread appends frames to a thread-safe buffer.
- **Worker thread**: waits on key-up signal, runs transcription, then pastes. One `queue.Queue` between hotkey and worker is enough. No asyncio — it buys nothing here.

## Critical implementation details

These are hard-won macOS specifics. Do not deviate without testing on real hardware.

### Fn key capture (hotkey.py)
- Fn is a **modifier**, not a regular key. It arrives as `kCGEventFlagsChanged`, not keyDown/keyUp. Listen for `flagsChanged` and check `kCGEventFlagMaskSecondaryFn` (0x800000) in the event flags: flag present = pressed, absent = released.
- Use `CGEventTapCreate` at the session level (`kCGSessionEventTap`) as a **listen-only** tap (`kCGEventTapOptionListenOnly`) — we never swallow the event.
- `pynput` does NOT reliably capture Fn on macOS. Use Quartz directly via pyobjc.
- Guard against other modifiers: Fn+arrow (page up/down etc.) also fires flagsChanged. Only trigger when Fn is the change and debounce transitions (track previous flag state).

### Transcription (transcriber.py)
- Load the model **once at startup** and keep it resident. Per-utterance model loading costs 1–2s and destroys the latency budget.
- Run one **dummy inference at startup** — first Metal inference has ~1s of kernel-compilation warmup; eat that cost before the user's first real utterance.
- Input contract: 16kHz mono float32 numpy array in [-1, 1]. Whisper requires exactly this — resample nothing, record at 16kHz from the start.
- **Beam search is selected by the model constructor's `params_sampling_strategy`** (0 greedy, 1 beam), *not* by passing `beam_search=` to `transcribe()`. Passing only the latter silently leaves decoding greedy — this cost a whole benchmark round to discover.
- Hallucination guards are set per call (`entropy_thold`, `logprob_thold`, `no_speech_thold`, `temperature=0`, `no_context=True`, `suppress_blank`). Params are probed against `pywhispercpp.constants.PARAMS_SCHEMA` because the binding raises on unknown keys and the set has changed across versions.
- `no_context=True` does **not** disable `initial_prompt` — vocabulary biasing still works (verified).
- **Do not use `suppress_nst`/`suppress_non_speech_tokens` to kill `[BLANK_AUDIO]`.** It makes things worse: whisper then emits a plausible-looking "you" instead of an obvious annotation. Gate on VAD before inference and filter annotations after.

### Whisper never returns nothing
Fed silence or a keyboard click, whisper invents text: `[BLANK_AUDIO]`, `(click)`, "you", "Thank you.". This is the single most user-visible failure mode and it is defended in three layers, in this order:
1. **`audio.has_speech()` gates inference entirely** — a stray Fn tap costs 0ms and yields "". This is the real fix; the rest is insurance.
2. **`transcriber.strip_annotations()`** removes bracketed sound-event annotations. It must keep genuinely dictated parentheses ("meet me at 5 (or 6)") — only spans that are ALL-CAPS or match a known non-speech word are removed.
3. **`transcriber.is_hallucination()`** discards transcripts that are *entirely* a known silence phrase. Whole-transcript only — "I said thank you to her" must survive.

Never pad short audio with `np.zeros`: a run of mathematically perfect silence is not a sound any mic makes, and it is precisely what triggers `[BLANK_AUDIO]`. Use `audio.pad_to_seconds()`, which dithers at the clip's own noise floor.

### Audio (recorder.py, audio.py)
- `sounddevice.InputStream`, samplerate=16000, channels=1, dtype="float32". Keep the stream **open permanently** — opening a stream on key-down adds 100–300ms of latency. Recording toggles a flag, not the stream.
- A **pre-roll ring buffer** runs even while idle, and `start()` seeds the recording from it. People start talking before the key registers; the clipped first word otherwise reads as a transcription error.
- `stop()` moves the chunks into a completed-utterance queue rather than leaving them live, so a fast second Fn press cannot destroy an utterance the worker has not collected yet. It also admits exactly one more audio block (the one in flight at key-release) so the final consonant is not clipped.
- **`take()` waits briefly for that block, so it must never be called from the tap callback.** The worker calls it. A slow tap callback gets the event tap disabled by macOS.
- Peak-normalize before inference (`audio.normalize`), with a gain ceiling — without the ceiling, near-silence gets amplified into full-scale noise, which whisper reliably hallucinates from.

### Learned corrections (vocabulary.py, corrections.py)
A learned substitution rewrites **every future transcript**, so a bad one is permanent corruption, not a one-off error. This shipped broken once: dictating into a chat box, hitting Enter, and having the field revert to its "Write a message" placeholder was read as a correction, and the app taught itself `end → Write a message`. Every later transcript containing "end" was silently mangled.

Guards, all of which must stay:
- `vocabulary.rejection_reason()` refuses single short/everyday-word triggers, wildly-longer replacements, and pairs that are not phonetically plausible.
- `corrections.retained_ratio()` requires the field to still contain most of what was pasted — the signal that distinguishes "user fixed a word" from "field was sent/cleared/replaced".
- `note_paste` only arms the watcher if the pasted text is actually visible in the field, and snapshots carry a timestamp so stale ones expire.
- `Vocabulary._purge_unsafe()` repairs already-poisoned stores on load.

Learning must be **visible** — it surfaces a `Toast`. Logging to a terminal the user is not watching is what made this invisible for so long.

### Pasting (paster.py)
- Write text to `NSPasteboard.generalPasteboard()` (clear, then `setString_forType_` with `NSPasteboardTypeString`).
- Synthesize Cmd+V with `CGEventCreateKeyboardEvent` (keycode 9 = V), setting `kCGEventFlagMaskCommand`, post keyDown then keyUp to `kCGHIDEventTap`. Small sleep (~50ms) between clipboard write and paste — some apps race.
- Save the previous clipboard string before overwriting and restore it ~300ms after pasting. Only handle the plain-string case; don't try to preserve rich clipboard types in v1.
- Do NOT use per-character `CGEventKeyboardSetUnicodeString` typing as the primary path — it's slower and drops characters in some apps. It may be added later as a fallback config option.

### Permissions (document in README, check at startup)
- The host app (Terminal / iTerm — whatever launches the script) needs **Input Monitoring** and **Accessibility** in System Settings → Privacy & Security, plus **Microphone** on first record.
- macOS never re-prompts after a denial — users must fix it manually in System Settings. At startup, verify the event tap was created successfully (`CGEventTapCreate` returns None on missing permission) and print an actionable error naming the exact settings pane.
- User must set System Settings → Keyboard → "Press 🌐 key to" → **Do Nothing**. The macOS default opens the **Emoji & Symbols** picker on a quick Fn tap, which covers the screen and steals focus mid-paste; other values start Apple's dictation, which fights ours for the mic. `hotkey.fn_key_conflict()` reads `AppleFnUsageType` from `com.apple.HIToolbox` at startup and warns; note that the key being **absent** means the macOS default (emoji), not "fine". We cannot change a system preference for the user — warn, don't attempt.

## Commands

```bash
uv sync                          # install deps
uv run voice2text                # run the app (entry point in pyproject)
uv run pytest                    # run tests
uv run python -m voice2text.hotkey       # standalone: prints Fn down/up
uv run python -m voice2text.recorder     # standalone: record 3s, save wav
uv run python -m voice2text.transcriber tests/fixtures/hello.wav  # standalone
```

Every module in `src/voice2text/` should have an `if __name__ == "__main__":` block for standalone manual testing, since most functionality (key taps, mic, paste) can't run in CI.

## Testing

- CI-safe tests: transcriber against fixture wavs (skip if model not downloaded), buffer logic in recorder, config sanity. Mock Quartz/AppKit — never import-fail on Linux CI.
- Everything touching real input devices or event taps is manual-test only via the `__main__` blocks above. Document manual test steps in the PR description.
- **Claude Code cannot fully verify this app end-to-end** (no mic, no Fn key, no GUI in the sandbox). After changes to hotkey.py or paster.py, say explicitly what needs manual verification instead of claiming it works.

## Code style

- Type hints everywhere; `ruff` for lint + format (`uv run ruff check`, `uv run ruff format`).
- Each module exposes a small class (`HotkeyListener`, `Recorder`, `Transcriber`, `Paster`) with no cross-imports between sibling modules — only `main.py` wires them together. Keep it this way; it's what makes standalone testing possible.
- Log with `logging`, not print (except the startup banner). One `--verbose` flag flips to DEBUG.
- No global mutable state outside class instances.

## Known future work (do not build unless asked)

- **LLM post-processing pass.** This is the largest remaining gap versus Wispr Flow, which runs its raw transcript through an LLM for punctuation, capitalization, formatting, and app-appropriate tone — that is where much of its perceived accuracy comes from, not just the acoustic model. Doing this locally means a small on-device LLM behind a strict latency budget; doing it via API breaks the "nothing leaves your Mac" promise and must be explicitly opt-in.
- **Context awareness.** Wispr Flow reads the focused app and surrounding text to bias output. A cheap subset is already possible here: the Accessibility plumbing in `corrections.py` can read the focused field, and that text could seed `initial_prompt`. Privacy implications need thinking through first.
- Streaming partial inference while the key is held (cuts perceived latency).
- Menu bar UI (rumps, or a Swift rewrite).
- Alternative engines (Parakeet via MLX) behind the same Transcriber interface.

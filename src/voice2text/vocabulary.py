"""Persistent custom-vocabulary and learned-corrections store.

Two things live here, both persisted as JSON at ``config.VOCAB_PATH``:

* **terms** — words/phrases (software names, jargon) fed to whisper as an
  ``initial_prompt`` so it biases toward those spellings. Probabilistic: it
  nudges, it does not guarantee.
* **substitutions** — literal ``wrong -> right`` fixes applied to the
  transcript after inference. Deterministic: once learned, always applied, in
  every app.

Pure stdlib (no macOS deps) so it is unit-testable on CI. The store is
thread-safe; the worker thread reads it every utterance and the correction
watcher writes to it.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path

from voice2text import config

logger = logging.getLogger(__name__)

# Keep the biasing prompt bounded — whisper only reads ~224 prompt tokens.
_MAX_PROMPT_CHARS = 800


def _normalize(phrase: str) -> str:
    """Lowercase + collapse whitespace, for case-insensitive matching/dedup."""
    return re.sub(r"\s+", " ", phrase).strip().lower()


def rejection_reason(wrong: str, right: str) -> str:
    """Why ``wrong -> right`` is unsafe to learn, or "" if it is fine.

    A substitution rewrites *every future transcript*, so a bad one is not a
    one-off error — it is permanent corruption. This function is the gate that
    was missing when the store taught itself ``end -> Write a message`` from a
    chat box that had reverted to its placeholder after the message was sent;
    every later dictation containing "end" was silently mangled.

    Pure and stdlib-only so the rules are unit-tested without a mic or a model.
    """
    wrong_n, right_n = _normalize(wrong), _normalize(right)

    if not wrong_n or not right_n:
        return "empty"
    if wrong_n == right_n:
        return "identical"
    if len(wrong_n) < config.CORRECTION_MIN_TRIGGER_CHARS:
        return f"trigger {wrong_n!r} is too short to rewrite globally"

    wrong_words = wrong_n.split()
    # Reject only when the *whole* trigger is everyday words. A phrase with one
    # distinctive word ("get hub" -> "GitHub") is a real mishearing and safe;
    # "end" or "the end" would rewrite ordinary English everywhere.
    if all(w in config.CORRECTION_STOPWORDS for w in wrong_words):
        return f"trigger {wrong_n!r} is ordinary English"
    if len(right_n) > len(wrong_n) * config.CORRECTION_MAX_LENGTH_RATIO:
        return f"replacement {right_n!r} is far longer than {wrong_n!r}"
    if len(right_n.split()) > len(wrong_words) + 2:
        return f"replacement {right_n!r} adds too many words"
    # A correction fixes how a word was *heard*; a wholly unrelated replacement
    # is a sign the field was cleared or replaced rather than edited.
    if not _plausibly_similar(wrong_n, right_n):
        return f"{wrong_n!r} and {right_n!r} are not plausibly the same utterance"
    return ""


def _plausibly_similar(wrong: str, right: str) -> bool:
    """True if two strings could be the same speech heard two ways.

    Mishearings share sound: "cube control"/"kubectl", "get hub"/"github".
    Requires either a shared first letter or meaningful character overlap, both
    cheap proxies for phonetic similarity that need no pronunciation model.
    """
    import difflib

    if wrong[0] == right[0]:
        return True
    return difflib.SequenceMatcher(None, wrong, right).ratio() >= 0.45


class Vocabulary:
    """Load/save custom terms and learned substitutions."""

    def __init__(self, path: Path = config.VOCAB_PATH) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._terms: list[str] = []
        self._subs: dict[str, str] = {}  # normalized wrong -> right (display form)
        self._load()

    def _load(self) -> None:
        with self._lock:
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return
            terms = data.get("terms", [])
            subs = data.get("substitutions", {})
            if isinstance(terms, list):
                self._terms = [str(t) for t in terms if str(t).strip()]
            if isinstance(subs, dict):
                self._subs = {_normalize(k): str(v) for k, v in subs.items() if str(v).strip()}
        self._purge_unsafe()

    def _purge_unsafe(self) -> None:
        """Drop stored substitutions that today's safety rules would refuse.

        Existing stores were written before those rules existed and can hold
        entries that corrupt every transcript (the shipped bug wrote
        ``end -> Write a message``). Purging on load repairs them in place
        instead of requiring the user to find and delete the JSON by hand.
        """
        with self._lock:
            bad = {w: r for w, r in self._subs.items() if rejection_reason(w, r)}
            if not bad:
                return
            for wrong in bad:
                del self._subs[wrong]
            # Terms only ever bias the prompt, but a term that came in with a
            # bad substitution is just as likely to be junk.
            orphaned = {_normalize(r) for r in bad.values()}
            self._terms = [t for t in self._terms if _normalize(t) not in orphaned]
            self._save()
        for wrong, right in bad.items():
            logger.warning(
                "vocabulary: removed unsafe learned correction %r -> %r (%s)",
                wrong,
                right,
                rejection_reason(wrong, right),
            )

    def _save(self) -> None:
        with self._lock:
            payload = {"terms": self._terms, "substitutions": self._subs}
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_suffix(self._path.suffix + ".tmp")
                tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
                tmp.replace(self._path)
            except OSError:
                logger.exception("could not write vocabulary to %s", self._path)

    def terms(self) -> list[str]:
        with self._lock:
            return list(self._terms)

    def substitutions(self) -> dict[str, str]:
        with self._lock:
            return dict(self._subs)

    def add_term(self, term: str) -> bool:
        """Add a biasing term. Returns True if it was new."""
        term = re.sub(r"\s+", " ", term).strip()
        if not term:
            return False
        with self._lock:
            if any(_normalize(t) == _normalize(term) for t in self._terms):
                return False
            self._terms.append(term)
            self._save()
        logger.info("vocabulary: added term %r", term)
        return True

    def learn(self, wrong: str, right: str) -> bool:
        """Learn a ``wrong -> right`` correction and add ``right`` as a term.

        Returns True if anything changed. Unsafe substitutions (see
        :func:`rejection_reason`) are refused and logged rather than stored.
        """
        wrong_n = _normalize(wrong)
        right = re.sub(r"\s+", " ", right).strip()
        reason = rejection_reason(wrong_n, right)
        if reason:
            logger.info("vocabulary: refused to learn %r -> %r (%s)", wrong, right, reason)
            return False
        with self._lock:
            sub_changed = self._subs.get(wrong_n) != right
            self._subs[wrong_n] = right
            term_new = not any(_normalize(t) == _normalize(right) for t in self._terms)
            if term_new:
                self._terms.append(right)
            if sub_changed or term_new:
                self._save()
        if sub_changed:
            logger.info("vocabulary: learned %r -> %r", wrong, right)
        if term_new:
            logger.info("vocabulary: added term %r", right)
        return sub_changed or term_new

    def reset_terms(self) -> None:
        """Drop all biasing terms (leaves substitutions alone)."""
        with self._lock:
            self._terms = []
            self._save()

    def forget(self, wrong: str) -> bool:
        """Remove a learned ``wrong -> right`` substitution. Returns True if found."""
        wrong_n = _normalize(wrong)
        with self._lock:
            if wrong_n not in self._subs:
                return False
            del self._subs[wrong_n]
            self._save()
        logger.info("vocabulary: forgot correction for %r", wrong)
        return True

    def initial_prompt(self) -> str:
        """A biasing prompt built from the terms, or "" if there are none.

        Whisper treats ``initial_prompt`` as *text that preceded this audio*,
        so it biases best when it reads like natural transcript rather than a
        label. Terms are truncated to whole entries so the prompt never ends
        mid-word, which would bias toward a fragment.
        """
        with self._lock:
            terms = list(self._terms)
        if not terms:
            return ""

        prefix = "The following transcript uses these terms: "
        out = prefix
        for i, term in enumerate(terms):
            piece = term if i == 0 else f", {term}"
            if len(out) + len(piece) + 1 > _MAX_PROMPT_CHARS:
                break
            out += piece
        return "" if out == prefix else out + "."

    def apply_substitutions(self, text: str) -> str:
        """Apply learned ``wrong -> right`` fixes to ``text`` (case-insensitive)."""
        if not text:
            return text
        with self._lock:
            items = sorted(self._subs.items(), key=lambda kv: len(kv[0]), reverse=True)
        for wrong_n, right in items:
            pattern = re.compile(rf"\b{re.escape(wrong_n)}\b", re.IGNORECASE)
            text = pattern.sub(lambda _m, r=right: r, text)
        return text


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    vocab = Vocabulary()

    argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help"):
        print(
            "usage:\n"
            "  python -m voice2text.vocabulary list\n"
            "  python -m voice2text.vocabulary add <term>\n"
            "  python -m voice2text.vocabulary learn <wrong words> :: <right words>\n"
            "  python -m voice2text.vocabulary forget <wrong words>\n"
            "  python -m voice2text.vocabulary clear\n"
            "  python -m voice2text.vocabulary check <wrong words> :: <right words>\n"
            f"\nstore: {config.VOCAB_PATH}"
        )
        raise SystemExit(0)

    cmd = argv[0]
    if cmd == "list":
        terms = vocab.terms()
        subs = vocab.substitutions()
        print(f"store: {config.VOCAB_PATH}\n")
        print(f"terms ({len(terms)}) — biased toward during transcription:")
        for t in terms:
            print(f"  {t}")
        if not terms:
            print("  (none)")
        print(f"\nsubstitutions ({len(subs)}) — rewritten in every transcript:")
        for k, v in subs.items():
            print(f"  {k!r} -> {v!r}")
        if not subs:
            print("  (none)")
        if subs:
            print("\nRemove a wrong one with:  ... vocabulary forget <wrong words>")
    elif cmd == "clear":
        subs, terms = vocab.substitutions(), vocab.terms()
        for wrong in subs:
            vocab.forget(wrong)
        vocab.reset_terms()
        print(f"cleared {len(subs)} substitution(s) and {len(terms)} term(s)")
    elif cmd == "check" and "::" in argv:
        i = argv.index("::")
        wrong, right = " ".join(argv[1:i]), " ".join(argv[i + 1 :])
        reason = rejection_reason(wrong, right)
        print(f"{wrong!r} -> {right!r}: {reason or 'would be accepted'}")
    elif cmd == "add" and len(argv) >= 2:
        term = " ".join(argv[1:])
        print(f"added {term!r}" if vocab.add_term(term) else f"{term!r} already present")
    elif cmd == "learn" and "::" in argv:
        i = argv.index("::")
        wrong, right = " ".join(argv[1:i]), " ".join(argv[i + 1 :])
        print(
            f"learned {wrong!r} -> {right!r}" if vocab.learn(wrong, right) else "nothing to learn"
        )
    elif cmd == "forget" and len(argv) >= 2:
        wrong = " ".join(argv[1:])
        print(f"forgot {wrong!r}" if vocab.forget(wrong) else f"no correction for {wrong!r}")
    else:
        print("bad usage; run with --help", file=sys.stderr)
        raise SystemExit(2)

"""Regression tests for the correction-learning safety rails.

These encode the shipped bug: the app taught itself ``end -> Write a message``
from a chat box that reverted to its placeholder after the message was sent,
then rewrote the word "end" in every later transcript. A learned substitution
applies forever and everywhere, so the bar for accepting one is high.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from voice2text.corrections import diff_corrections, retained_ratio
from voice2text.vocabulary import Vocabulary, rejection_reason


def _vocab(tmp_path: Path) -> Vocabulary:
    return Vocabulary(path=tmp_path / "vocabulary.json")


class TestRejectionReason:
    @pytest.mark.parametrize(
        ("wrong", "right"),
        [
            ("end", "Write a message"),  # the exact shipped corruption
            ("hello", "Write a message"),
            ("act as", "Write"),
            ("the end", "Write a message"),
            ("this", "Send a message to the team"),
            ("you", "Write"),
            ("a", "something"),
            ("message", "Write a message"),
        ],
    )
    def test_unsafe_substitutions_are_refused(self, wrong: str, right: str) -> None:
        assert rejection_reason(wrong, right) != ""

    @pytest.mark.parametrize(
        ("wrong", "right"),
        [
            ("cube control", "kubectl"),
            ("get hub", "GitHub"),
            ("post gres", "Postgres"),
            ("pie torch", "PyTorch"),
            ("numb pie", "NumPy"),
            ("jason", "JSON"),
            ("claud", "Claude"),
        ],
    )
    def test_real_mishearings_are_accepted(self, wrong: str, right: str) -> None:
        assert rejection_reason(wrong, right) == ""

    def test_identical_is_refused(self) -> None:
        assert rejection_reason("kubectl", "kubectl") != ""

    def test_empty_is_refused(self) -> None:
        assert rejection_reason("", "something") != ""
        assert rejection_reason("something", "") != ""


class TestVocabularyRefusesUnsafeLearning:
    def test_learn_refuses_and_stores_nothing(self, tmp_path: Path) -> None:
        v = _vocab(tmp_path)
        assert v.learn("end", "Write a message") is False
        assert v.substitutions() == {}

    def test_transcript_is_not_mangled_after_refusal(self, tmp_path: Path) -> None:
        v = _vocab(tmp_path)
        v.learn("end", "Write a message")
        sentence = "Let me know when you get to the end of the file."
        assert v.apply_substitutions(sentence) == sentence

    def test_safe_learning_still_works(self, tmp_path: Path) -> None:
        v = _vocab(tmp_path)
        assert v.learn("cube control", "kubectl") is True
        assert v.apply_substitutions("Run cube control now") == "Run kubectl now"


class TestSelfRepairOfPoisonedStore:
    def test_existing_unsafe_rules_are_purged_on_load(self, tmp_path: Path) -> None:
        """Stores written before these rules existed must repair themselves."""
        path = tmp_path / "vocabulary.json"
        path.write_text(
            '{"terms": ["Write a message", "kubectl"],'
            ' "substitutions": {"end": "Write a message", "cube control": "kubectl"}}',
            encoding="utf-8",
        )
        v = Vocabulary(path=path)
        assert "end" not in v.substitutions()
        assert v.substitutions().get("cube control") == "kubectl"

    def test_purge_is_persisted(self, tmp_path: Path) -> None:
        path = tmp_path / "vocabulary.json"
        path.write_text('{"terms": [], "substitutions": {"end": "Write a message"}}', "utf-8")
        Vocabulary(path=path)
        assert Vocabulary(path=path).substitutions() == {}

    def test_orphaned_terms_are_dropped(self, tmp_path: Path) -> None:
        """A term that arrived with a bad substitution is junk too, and it
        would otherwise keep biasing the model via initial_prompt."""
        path = tmp_path / "vocabulary.json"
        path.write_text(
            '{"terms": ["Write a message"], "substitutions": {"end": "Write a message"}}',
            encoding="utf-8",
        )
        v = Vocabulary(path=path)
        assert v.terms() == []
        assert v.initial_prompt() == ""


class TestRetainedRatio:
    def test_cleared_field_retains_nothing(self) -> None:
        assert retained_ratio("", "Say hello to the team") == 0.0

    def test_placeholder_replacement_retains_nothing(self) -> None:
        assert retained_ratio("Write a message", "Say hello to the team") == 0.0

    def test_edited_field_retains_most(self) -> None:
        ratio = retained_ratio("Deploy it with kubectl now.", "Deploy it with cube control now.")
        assert ratio > 0.5


class TestDiffCorrections:
    @pytest.mark.parametrize(
        ("before", "after", "pasted"),
        [
            # Chat box reverting to its placeholder after the message is sent.
            ("Say hello to the team", "Write a message", "Say hello to the team"),
            ("hello", "Write a message", "hello"),
            ("Deploy it now", "", "Deploy it now"),
        ],
    )
    def test_field_replacement_is_not_a_correction(
        self, before: str, after: str, pasted: str
    ) -> None:
        assert diff_corrections(before, after, pasted) == []

    def test_genuine_in_place_edit_is_learned(self) -> None:
        learned = diff_corrections(
            "Deploy it with cube control now.",
            "Deploy it with kubectl now.",
            "Deploy it with cube control now.",
        )
        assert learned == [("cube control", "kubectl")]

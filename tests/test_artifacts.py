"""Tests for the non-speech artifact filter.

These cover the reported bug where a stray Fn tap pasted literal "[BLANK_AUDIO]"
or "(click)" into the focused app. Pure string handling — no model needed.
"""

from __future__ import annotations

import pytest

from voice2text.transcriber import clean_text, is_hallucination, strip_annotations


class TestStripAnnotations:
    @pytest.mark.parametrize(
        "raw",
        [
            "[BLANK_AUDIO]",
            "[ Silence ]",
            "[SILENCE]",
            "(click)",
            "[click]",
            "(clicking)",
            "*click*",
            "[MUSIC PLAYING]",
            "(keyboard typing)",
            "[LAUGHTER]",
            "(applause)",
            "[inaudible]",
            "(background noise)",
        ],
    )
    def test_whole_transcript_annotations_are_removed(self, raw: str) -> None:
        assert strip_annotations(raw) == ""

    def test_annotation_removed_from_within_speech(self) -> None:
        assert strip_annotations("(click) Deploy the app now.") == "Deploy the app now."

    def test_trailing_annotation_removed(self) -> None:
        assert strip_annotations("Deploy the app now. [BLANK_AUDIO]") == "Deploy the app now."

    @pytest.mark.parametrize(
        "raw",
        [
            "Use the function (see docs) for that.",
            "Meet me at 5 (or 6) tomorrow.",
            "The rate (currently 4.5%) is fixed.",
        ],
    )
    def test_legitimate_parentheses_are_kept(self, raw: str) -> None:
        """Dictated asides must survive; only sound-event annotations go."""
        assert strip_annotations(raw) == raw

    def test_text_without_brackets_is_untouched(self) -> None:
        assert strip_annotations("Hello world.") == "Hello world."

    def test_empty_string(self) -> None:
        assert strip_annotations("") == ""


class TestIsHallucination:
    @pytest.mark.parametrize(
        "raw",
        [
            "you",
            "You.",
            "Thank you.",
            "Thanks for watching!",
            "Bye.",
            "Subtitles by the Amara.org community",
            ".",
        ],
    )
    def test_known_silence_hallucinations(self, raw: str) -> None:
        assert is_hallucination(raw)

    @pytest.mark.parametrize(
        "raw",
        [
            "I said thank you to her.",
            "Thank you for the detailed review, it was helpful.",
            "You should refactor the recorder module.",
            "Bye for now, talk tomorrow.",
        ],
    )
    def test_real_sentences_containing_those_words_survive(self, raw: str) -> None:
        """Only a whole-transcript match is a hallucination."""
        assert not is_hallucination(raw)

    def test_empty_is_not_a_hallucination(self) -> None:
        assert not is_hallucination("")


class TestCleanText:
    @pytest.mark.parametrize(
        "raw",
        ["[BLANK_AUDIO]", "(click)", "[BLANK_AUDIO] you", "...", "  ", "Thank you."],
    )
    def test_junk_becomes_empty(self, raw: str) -> None:
        assert clean_text(raw) == ""

    def test_real_speech_survives(self) -> None:
        assert clean_text(" Hello world, this is a test. ") == "Hello world, this is a test."

    def test_speech_after_annotation_survives(self) -> None:
        assert clean_text("[BLANK_AUDIO] Deploy the app now.") == "Deploy the app now."

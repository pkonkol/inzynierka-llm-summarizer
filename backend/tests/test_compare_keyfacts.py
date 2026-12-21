"""Validation of key facts from another extractor: completeness from an alignment, paired differences, verdict, answer cache."""

from pathlib import Path

import pytest

from app.schemas.judges import AlignmentJudgement, KeyfactMatch
from calibration.compare_keyfacts import (
    AGREEMENT_TOLERANCE,
    AnswerCache,
    ComparisonRow,
    EntryCompleteness,
    agreement_verdict,
    alignment_completeness,
    paired_differences,
)

FIRST = "ollama:qwen3.8:27b"
SECOND = "ollama:qwen3.5:4b"


def _alignment(*matches: tuple[bool, list[int]]) -> AlignmentJudgement:
    return AlignmentJudgement(
        keyfacts=[
            KeyfactMatch(keyfact_index=index, present=present, sentence_indices=sentences)
            for index, (present, sentences) in enumerate(matches)
        ]
    )


def _row(difference: float, ci_low: float | None, ci_high: float | None) -> ComparisonRow:
    return ComparisonRow("k", "p", difference, ci_low, ci_high, 100, "")


def test_alignment_completeness_is_the_share_of_present_key_facts() -> None:
    alignment = _alignment((True, [0]), (False, []), (True, [1]), (False, []))

    assert alignment_completeness(alignment, sentence_count=2) == 0.5


def test_alignment_completeness_rejects_a_present_key_fact_without_sentences() -> None:
    with pytest.raises(ValueError, match="present=True"):
        alignment_completeness(_alignment((True, [])), sentence_count=2)


def test_alignment_completeness_rejects_a_sentence_outside_the_summary() -> None:
    with pytest.raises(ValueError, match="missing sentences"):
        alignment_completeness(_alignment((True, [3])), sentence_count=2)


def test_paired_differences_use_only_sources_both_models_have() -> None:
    completeness = [
        EntryCompleteness(("set", "a"), FIRST, stored=0.6, new=0.5),
        EntryCompleteness(("set", "a"), SECOND, stored=0.4, new=0.4),
        EntryCompleteness(("set", "b"), FIRST, stored=0.8, new=0.7),
        EntryCompleteness(("set", "b"), SECOND, stored=0.6, new=0.4),
        EntryCompleteness(("set", "c"), FIRST, stored=1.0, new=1.0),  # no SECOND summary
    ]

    stored, new, change = paired_differences(completeness, (FIRST, SECOND), "ds", "oss")

    assert (stored.n, new.n, change.n) == (2, 2, 2)
    assert stored.difference == pytest.approx(0.2)
    assert new.difference == pytest.approx(0.2)
    assert change.difference == pytest.approx(0.0)
    assert stored.keyfacts == "stored (ds)"
    assert new.keyfacts == "new (oss)"
    assert change.verdict != ""
    assert stored.verdict == new.verdict == ""


def test_paired_differences_subtract_second_from_first() -> None:
    completeness = [
        EntryCompleteness(("set", key), model, stored=value, new=value)
        for key in ("a", "b", "c")
        for model, value in ((FIRST, 0.7), (SECOND, 0.5))
    ]

    stored, _new, _change = paired_differences(completeness, (FIRST, SECOND), "ds", "oss")

    assert stored.difference == pytest.approx(0.2)
    assert stored.pair == f"{FIRST} - {SECOND}"


def test_verdict_agrees_when_the_change_is_narrow_and_the_sign_holds() -> None:
    verdict = agreement_verdict(
        _row(0.0, -0.02, 0.02), _row(0.02, 0.0, 0.04), _row(0.015, 0.0, 0.03)
    )

    assert verdict == "agree"


def test_verdict_disagrees_when_the_change_interval_leaves_the_tolerance() -> None:
    wide = AGREEMENT_TOLERANCE + 0.01
    verdict = agreement_verdict(
        _row(0.0, -wide, 0.01), _row(0.02, 0.0, 0.04), _row(0.02, 0.0, 0.04)
    )

    assert verdict.startswith("disagree")
    assert "interval" in verdict


def test_verdict_disagrees_when_the_difference_changes_sign() -> None:
    verdict = agreement_verdict(
        _row(-0.02, -0.03, -0.01), _row(0.01, -0.01, 0.03), _row(-0.01, -0.03, 0.01)
    )

    assert verdict == "disagree: sign differs"


def test_verdict_is_undecided_without_an_interval() -> None:
    assert agreement_verdict(
        _row(0.0, None, None), _row(0.0, None, None), _row(0.0, None, None)
    ).startswith("undecided")


def test_answer_cache_survives_a_restart_and_counts_hits(tmp_path: Path) -> None:
    path = tmp_path / "cache.jsonl"
    AnswerCache(path).put("k", {"completeness": 0.5})

    reopened = AnswerCache(path)

    assert reopened.get("k") == {"completeness": 0.5}
    assert reopened.get("missing") is None
    assert reopened.hits == 1

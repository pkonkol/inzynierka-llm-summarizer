"""Validation of key facts from another extractor: completeness from an alignment, paired differences, verdict, answer cache."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.schemas.judges import AlignmentJudgement, KeyfactMatch
from app.services.metrics.fact_level_judges import JudgeModelRef
from calibration import compare_keyfacts
from calibration.compare_keyfacts import (
    AnswerCache,
    ComparisonRow,
    EntryCompleteness,
    agreement_verdict,
    align_summaries,
    alignment_completeness,
    paired_differences,
    require_one_run_per_model_and_set,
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


@pytest.mark.parametrize(
    ("ci_low", "ci_high"),
    [pytest.param(-0.035, 0.01, id="below"), pytest.param(-0.01, 0.035, id="above")],
)
def test_verdict_disagrees_when_the_change_interval_leaves_three_points(
    ci_low: float, ci_high: float
) -> None:
    verdict = agreement_verdict(
        _row(0.0, ci_low, ci_high), _row(0.02, 0.0, 0.04), _row(0.02, 0.0, 0.04)
    )

    assert verdict == "disagree: interval outside ±0.03"


def test_verdict_agrees_up_to_three_points() -> None:
    verdict = agreement_verdict(
        _row(0.0, -0.03, 0.03), _row(0.02, 0.0, 0.04), _row(0.02, 0.0, 0.04)
    )

    assert verdict == "agree"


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


def _completeness_rows(stored_gap: float, new_gap: float, sources: int) -> list[EntryCompleteness]:
    """FIRST beats SECOND by stored_gap on stored key facts and by new_gap on new ones, on every source."""
    return [
        item
        for index in range(sources)
        for item in (
            EntryCompleteness(
                ("set", str(index)), FIRST, stored=0.5 + stored_gap, new=0.5 + new_gap
            ),
            EntryCompleteness(("set", str(index)), SECOND, stored=0.5, new=0.5),
        )
    ]


def test_paired_differences_agree_when_both_key_fact_sets_give_the_same_gap() -> None:
    rows = paired_differences(
        _completeness_rows(0.04, 0.04, sources=30), (FIRST, SECOND), "ds", "oss"
    )

    change = rows[2]
    assert change.ci_low == pytest.approx(0.0)
    assert change.ci_high == pytest.approx(0.0)
    assert change.verdict == "agree"


def test_paired_differences_report_the_change_as_new_minus_stored() -> None:
    rows = paired_differences(
        _completeness_rows(0.02, 0.10, sources=30), (FIRST, SECOND), "ds", "oss"
    )

    change = rows[2]
    assert change.difference == pytest.approx(0.08)
    assert change.ci_low == pytest.approx(0.08)
    assert change.verdict == "disagree: interval outside ±0.03"


def _run(run_id: str, set_name: str, model: str, entries: list[SimpleNamespace]) -> SimpleNamespace:
    provider, name = model.split(":", 1)
    run = SimpleNamespace(
        id=run_id, evaluation_set_name=set_name, model_provider=provider, model_name=name
    )
    return SimpleNamespace(run=run, entries=entries)


def _judged_entry(entry_id: str, judge: str) -> SimpleNamespace:
    judgement = SimpleNamespace(
        judge_model=judge,
        sentences=["One.", "Two."],
        fact_level=SimpleNamespace(scores=SimpleNamespace(completeness=0.5)),
    )
    return SimpleNamespace(
        entry_id=entry_id,
        url=f"https://x/{entry_id}",
        ai_metrics=SimpleNamespace(judges=[judgement]),
    )


async def test_alignments_cached_for_one_key_fact_model_are_not_reused_for_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge = JudgeModelRef.parse("ollama:gpt-oss:20b")
    aligned: list[list[str]] = []

    async def fake_align(
        keyfacts: list[str], _sentences: list[str], _judge: JudgeModelRef
    ) -> tuple[AlignmentJudgement, None]:
        aligned.append(keyfacts)
        matches = [
            KeyfactMatch(keyfact_index=index, present=True, sentence_indices=[0])
            for index in range(len(keyfacts))
        ]
        return AlignmentJudgement(keyfacts=matches), None

    monkeypatch.setattr(compare_keyfacts, "align_keyfacts", fake_align)
    cache = AnswerCache(tmp_path / "cache.jsonl")
    runs = [_run("r1", "set", FIRST, [_judged_entry("e1", judge.model_id())])]
    keyfacts = {("set", "https://x/e1"): ["Fact."]}

    await align_summaries(runs, keyfacts, judge, JudgeModelRef.parse("ollama:a:1"), cache)
    await align_summaries(runs, keyfacts, judge, JudgeModelRef.parse("ollama:b:1"), cache)

    assert len(aligned) == 2


def test_two_runs_of_one_model_on_one_set_are_refused() -> None:
    runs = [
        _run("r1", "set", FIRST, []),
        _run("r2", "set", FIRST, []),
        _run("r3", "set", SECOND, []),
    ]

    with pytest.raises(ValueError, match="r1"):
        require_one_run_per_model_and_set(runs)


def test_one_run_per_model_and_set_passes() -> None:
    runs = [_run("r1", "a", FIRST, []), _run("r2", "b", FIRST, []), _run("r3", "a", SECOND, [])]

    require_one_run_per_model_and_set(runs)

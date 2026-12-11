"""Final E3 results table: summary quality per generator model and evaluation set, judged by one judge, with n and a bootstrap confidence interval."""

import csv
import dataclasses
from collections.abc import Callable
from pathlib import Path

import pytest

from app.schemas.evaluation_run_api import EvaluationRunEntryResponse, EvaluationRunResponse
from app.schemas.judges import (
    AlignmentJudgement,
    CoherenceJudgement,
    CoherenceResult,
    FactLevelResult,
    FactLevelScores,
    FaithfulnessJudgement,
    SummaryJudgement,
)
from app.schemas.usage import UsageMetadata
from calibration.compare_judges import RunWithEntries
from calibration.e3_results import METRICS, ResultRow, result_rows, write_results

JUDGE = "openrouter:tencent/hy4-flash"
OTHER_JUDGE = "openrouter:deepseek/deepseek-v4-pro"
MODEL_A = "openrouter:gen/model-a"
MODEL_B = "openrouter:gen/model-b"
SET_CNN = "e3-cnn_dailymail-50"
SET_GUMSUM = "e3-gumsum-50"
OPUS_PREFIX = "e3-opus-"
HUMAN_LABEL = "golden (human)"
OPUS_LABEL = "golden (Opus)"
JUDGE_METRICS = ("faithfulness", "completeness", "conciseness", "coherence")


# ---------------------------------------------------------------- builders


def _judgement(
    judge_id: str = JUDGE,
    faithfulness: float = 1.0,
    completeness: float = 1.0,
    conciseness: float = 1.0,
    coherent: bool = True,
) -> SummaryJudgement:
    return SummaryJudgement(
        judge_model=judge_id,
        sentences=["Sentence 0."],
        fact_level=FactLevelResult(
            scores=FactLevelScores(
                faithfulness=faithfulness,
                completeness=completeness,
                conciseness=conciseness,
                has_repetition=False,
                repeated_sentence_indices=[],
            ),
            faithfulness=FaithfulnessJudgement(sentences=[]),
            alignment=AlignmentJudgement(keyfacts=[]),
            judge_model=judge_id,
            prompt_version="v1+v1",
            usage=UsageMetadata(),
        ),
        coherence=CoherenceResult(
            judgement=CoherenceJudgement(coherent=coherent, reason="r"),
            judge_model=judge_id,
            prompt_version="v1",
            usage=UsageMetadata(),
        ),
        summarization_metric=None,
        error=None,
    )


def _errored(judge_id: str = JUDGE) -> SummaryJudgement:
    return SummaryJudgement(
        judge_model=judge_id,
        fact_level=None,
        coherence=None,
        summarization_metric=None,
        error="judge answered with garbage",
    )


def _without_coherence(judge_id: str = JUDGE) -> SummaryJudgement:
    return _judgement(judge_id).model_copy(update={"coherence": None})


def _without_fact_level(judge_id: str = JUDGE) -> SummaryJudgement:
    return _judgement(judge_id).model_copy(update={"fact_level": None})


def _cross(
    rouge1: float = 0.4, rouge2: float = 0.2, rougeL: float = 0.3, meteor: float | None = 0.35
) -> dict:
    return {"rouge1": rouge1, "rouge2": rouge2, "rougeL": rougeL, "meteor": meteor}


def _entry(
    entry_id: str = "e1",
    judges: list[SummaryJudgement] | None = None,
    ai_summary: str | None = "one two three",
    cross: dict | None = None,
    golden_summary: str = "gold one two",
    golden_judges: list[SummaryJudgement] | None = None,
) -> EvaluationRunEntryResponse:
    completed = ai_summary is not None
    return EvaluationRunEntryResponse.model_validate(
        {
            "entry_id": entry_id,
            "title": entry_id,
            "url": f"doc://{entry_id}",
            "golden_summary": golden_summary,
            "golden_judges": [j.model_dump(mode="json") for j in golden_judges or []],
            "ai_summary": ai_summary,
            "ai_metrics": {
                "summary": {"char_count": 10, "flesch_kincaid_grade": 1.0, "length_ratio": 0.3},
                "judges": [j.model_dump(mode="json") for j in judges or []],
            }
            if completed
            else None,
            "cross_metrics": (cross or _cross()) if completed else None,
            "status": "completed" if completed else "failed",
        }
    )


def _run(
    entries: list[EvaluationRunEntryResponse],
    set_name: str = SET_CNN,
    model: str = MODEL_A,
    run_id: str = "run-1",
) -> RunWithEntries:
    provider, name = model.split(":", 1)
    run = EvaluationRunResponse.model_validate(
        {
            "id": run_id,
            "evaluation_set_id": f"id-{set_name}",
            "evaluation_set_name": set_name,
            "model_provider": provider,
            "model_name": name,
            "processing_strategy": "direct",
            "summary_spec": {},
            "language": "en",
            "context_expansion_mode": "none",
            "status": "completed",
            "created_at": "2026-11-22T00:00:00Z",
            "entry_count": len(entries),
            "judge_aggregates": [],
        }
    )
    return RunWithEntries(run=run, entries=entries)


def _row(
    rows: list[ResultRow], summaries: str, metric: str, set_name: str = SET_CNN
) -> ResultRow | None:
    found = [
        row
        for row in rows
        if (row.summaries, row.metric, row.set_name) == (summaries, metric, set_name)
    ]
    assert len(found) <= 1, f"duplicate rows for {summaries} / {metric} / {set_name}"
    return found[0] if found else None


def _only(rows: list[ResultRow], summaries: str, metric: str, set_name: str = SET_CNN) -> ResultRow:
    row = _row(rows, summaries, metric, set_name)
    assert row is not None, f"no row for {summaries} / {metric} / {set_name}"
    return row


# ---------------------------------------------------------------- AI rows: judge metrics


def test_judge_metrics_are_the_mean_of_the_chosen_judges_scores() -> None:
    entries = [
        _entry(
            "e1", [_judgement(faithfulness=0.5, completeness=0.25, conciseness=1.0, coherent=True)]
        ),
        _entry(
            "e2", [_judgement(faithfulness=1.0, completeness=0.75, conciseness=0.5, coherent=True)]
        ),
    ]

    rows = result_rows([_run(entries)], JUDGE)

    assert _only(rows, MODEL_A, "faithfulness").mean == pytest.approx(0.75)
    assert _only(rows, MODEL_A, "completeness").mean == pytest.approx(0.5)
    assert _only(rows, MODEL_A, "conciseness").mean == pytest.approx(0.75)
    assert _only(rows, MODEL_A, "faithfulness").n == 2


def test_coherence_is_the_share_of_summaries_judged_coherent() -> None:
    entries = [
        _entry("e1", [_judgement(coherent=True)]),
        _entry("e2", [_judgement(coherent=False)]),
        _entry("e3", [_judgement(coherent=True)]),
        _entry("e4", [_judgement(coherent=False)]),
    ]

    rows = result_rows([_run(entries)], JUDGE)

    coherence = _only(rows, MODEL_A, "coherence")
    assert coherence.mean == pytest.approx(0.5)
    assert coherence.n == 4


def test_judgements_of_other_judge_models_are_ignored() -> None:
    entries = [
        _entry(
            "e1",
            [
                _judgement(OTHER_JUDGE, faithfulness=0.0, coherent=False),
                _judgement(JUDGE, faithfulness=0.8, coherent=True),
            ],
        )
    ]

    rows = result_rows([_run(entries)], JUDGE)

    assert _only(rows, MODEL_A, "faithfulness").mean == pytest.approx(0.8)
    assert _only(rows, MODEL_A, "coherence").mean == pytest.approx(1.0)


def test_a_summary_judged_only_by_another_judge_has_no_judge_metric_rows() -> None:
    entries = [_entry("e1", [_judgement(OTHER_JUDGE)])]

    rows = result_rows([_run(entries)], JUDGE)

    for metric in JUDGE_METRICS:
        assert _row(rows, MODEL_A, metric) is None


@pytest.mark.parametrize(
    "unusable",
    [_errored, _without_fact_level, _without_coherence],
    ids=["error", "no-fact-level", "no-coherence"],
)
def test_an_unusable_judgement_drops_the_summary_from_all_four_judge_metrics(
    unusable: Callable[[], SummaryJudgement],
) -> None:
    entries = [
        _entry("e1", [_judgement(faithfulness=0.4, coherent=False)]),
        _entry("e2", [unusable()]),
    ]

    rows = result_rows([_run(entries)], JUDGE)

    for metric in JUDGE_METRICS:
        assert _only(rows, MODEL_A, metric).n == 1
    assert _only(rows, MODEL_A, "faithfulness").mean == pytest.approx(0.4)
    assert _only(rows, MODEL_A, "coherence").mean == pytest.approx(0.0)


def test_a_summary_without_a_judgement_by_the_judge_still_counts_for_rouge_and_words() -> None:
    entries = [
        _entry("e1", [_judgement()], ai_summary="a b", cross=_cross(rouge1=0.2)),
        _entry("e2", [], ai_summary="a b c d", cross=_cross(rouge1=0.6)),
        _entry("e3", [_errored()], ai_summary="a b c d e f", cross=_cross(rouge1=0.4)),
    ]

    rows = result_rows([_run(entries)], JUDGE)

    assert _only(rows, MODEL_A, "faithfulness").n == 1
    rouge1 = _only(rows, MODEL_A, "rouge1")
    assert rouge1.n == 3
    assert rouge1.mean == pytest.approx(0.4)
    words = _only(rows, MODEL_A, "words")
    assert words.n == 3
    assert words.mean == pytest.approx(4.0)


# ---------------------------------------------------------------- AI rows: ROUGE, METEOR, words


def test_rouge_and_meteor_are_means_of_the_entries_cross_metrics() -> None:
    entries = [
        _entry("e1", [_judgement()], cross=_cross(0.2, 0.1, 0.15, 0.3)),
        _entry("e2", [_judgement()], cross=_cross(0.4, 0.3, 0.25, 0.5)),
    ]

    rows = result_rows([_run(entries)], JUDGE)

    assert _only(rows, MODEL_A, "rouge1").mean == pytest.approx(0.3)
    assert _only(rows, MODEL_A, "rouge2").mean == pytest.approx(0.2)
    assert _only(rows, MODEL_A, "rougeL").mean == pytest.approx(0.2)
    assert _only(rows, MODEL_A, "meteor").mean == pytest.approx(0.4)


def test_a_missing_meteor_is_left_out_of_the_mean_and_of_n() -> None:
    entries = [
        _entry("e1", [_judgement()], cross=_cross(meteor=0.2)),
        _entry("e2", [_judgement()], cross=_cross(meteor=None)),
        _entry("e3", [_judgement()], cross=_cross(meteor=0.4)),
    ]

    rows = result_rows([_run(entries)], JUDGE)

    meteor = _only(rows, MODEL_A, "meteor")
    assert meteor.n == 2
    assert meteor.mean == pytest.approx(0.3)
    assert _only(rows, MODEL_A, "rouge1").n == 3


def test_there_is_no_meteor_row_when_no_summary_has_meteor() -> None:
    entries = [_entry("e1", [_judgement()], cross=_cross(meteor=None))]

    rows = result_rows([_run(entries)], JUDGE)

    assert [row for row in rows if row.metric == "meteor" and row.summaries == MODEL_A] == []
    assert _only(rows, MODEL_A, "rouge1").n == 1


def test_words_count_whitespace_separated_words_of_the_ai_summary() -> None:
    entries = [
        _entry("e1", [_judgement()], ai_summary="one two  three\nfour\tfive"),
        _entry("e2", [_judgement()], ai_summary="one"),
    ]

    rows = result_rows([_run(entries)], JUDGE)

    assert _only(rows, MODEL_A, "words").mean == pytest.approx(3.0)


def test_an_entry_without_an_ai_summary_is_skipped_for_every_metric() -> None:
    entries = [
        _entry("e1", [_judgement(faithfulness=0.6)], ai_summary="a b c", cross=_cross(rouge1=0.5)),
        _entry("e2", [], ai_summary=None),
    ]

    rows = result_rows([_run(entries)], JUDGE)

    for metric in ("faithfulness", "rouge1", "words"):
        assert _only(rows, MODEL_A, metric).n == 1
    assert _only(rows, MODEL_A, "words").mean == pytest.approx(3.0)


def test_a_run_whose_entries_all_failed_yields_no_ai_rows() -> None:
    rows = result_rows([_run([_entry("e1", ai_summary=None)])], JUDGE)

    assert [row for row in rows if row.summaries == MODEL_A] == []


def test_ai_rows_carry_only_known_metrics() -> None:
    rows = result_rows([_run([_entry("e1", [_judgement()])])], JUDGE)

    assert {row.metric for row in rows} <= set(METRICS)
    assert {row.metric for row in rows if row.summaries == MODEL_A} == set(METRICS)


# ---------------------------------------------------------------- labels and pooling of runs


def test_ai_rows_are_labelled_with_provider_and_model_of_the_run() -> None:
    runs = [
        _run([_entry("e1", [_judgement(faithfulness=0.2)])], model=MODEL_A, run_id="run-a"),
        _run([_entry("e1", [_judgement(faithfulness=0.9)])], model=MODEL_B, run_id="run-b"),
    ]

    rows = result_rows(runs, JUDGE)

    assert _only(rows, MODEL_A, "faithfulness").mean == pytest.approx(0.2)
    assert _only(rows, MODEL_B, "faithfulness").mean == pytest.approx(0.9)


def test_two_runs_of_one_model_on_one_set_pool_their_summaries() -> None:
    runs = [
        _run([_entry("e1", [_judgement(faithfulness=0.2)])], run_id="run-1"),
        _run(
            [
                _entry("e1", [_judgement(faithfulness=0.4)]),
                _entry("e2", [_judgement(faithfulness=0.6)]),
            ],
            run_id="run-2",
        ),
    ]

    rows = result_rows(runs, JUDGE)

    faithfulness = _only(rows, MODEL_A, "faithfulness")
    assert faithfulness.n == 3
    assert faithfulness.mean == pytest.approx(0.4)


def test_the_same_model_on_two_sets_gets_one_row_per_set() -> None:
    runs = [
        _run([_entry("e1", [_judgement(faithfulness=0.2)])], set_name=SET_CNN, run_id="run-1"),
        _run([_entry("e1", [_judgement(faithfulness=0.8)])], set_name=SET_GUMSUM, run_id="run-2"),
    ]

    rows = result_rows(runs, JUDGE)

    assert _only(rows, MODEL_A, "faithfulness", SET_CNN).mean == pytest.approx(0.2)
    assert _only(rows, MODEL_A, "faithfulness", SET_GUMSUM).mean == pytest.approx(0.8)


def test_the_all_row_pools_the_summaries_of_every_set_of_a_model() -> None:
    # 1 summary at 0.0 in one set and 3 at 1.0 in another: pooled mean 0.75, not the mean of means 0.5
    runs = [
        _run([_entry("e1", [_judgement(faithfulness=0.0)])], set_name=SET_CNN, run_id="run-1"),
        _run(
            [_entry(f"e{i}", [_judgement(faithfulness=1.0)]) for i in range(3)],
            set_name=SET_GUMSUM,
            run_id="run-2",
        ),
    ]

    rows = result_rows(runs, JUDGE)

    pooled = _only(rows, MODEL_A, "faithfulness", "all")
    assert pooled.n == 4
    assert pooled.mean == pytest.approx(0.75)


def test_every_summaries_and_metric_pair_has_an_all_row() -> None:
    runs = [
        _run([_entry("e1", [_judgement()])], set_name=SET_CNN, model=MODEL_A, run_id="run-1"),
        _run([_entry("e1", [_judgement()])], set_name=SET_GUMSUM, model=MODEL_B, run_id="run-2"),
    ]

    rows = result_rows(runs, JUDGE)

    pairs = {(row.summaries, row.metric) for row in rows if row.set_name != "all"}
    pairs_with_all = {(row.summaries, row.metric) for row in rows if row.set_name == "all"}
    assert pairs
    assert pairs_with_all == pairs


# ---------------------------------------------------------------- reference rows


def test_human_references_are_scored_by_the_judge_and_labelled_golden_human() -> None:
    entries = [
        _entry(
            "e1",
            [_judgement()],
            golden_summary="a b c d",
            golden_judges=[_judgement(faithfulness=0.5, coherent=True)],
        ),
        _entry(
            "e2",
            [_judgement()],
            golden_summary="a b",
            golden_judges=[
                _judgement(OTHER_JUDGE, faithfulness=0.0),
                _judgement(faithfulness=1.0, coherent=False),
            ],
        ),
    ]

    rows = result_rows([_run(entries)], JUDGE)

    assert _only(rows, HUMAN_LABEL, "faithfulness").mean == pytest.approx(0.75)
    assert _only(rows, HUMAN_LABEL, "coherence").mean == pytest.approx(0.5)
    assert _only(rows, HUMAN_LABEL, "faithfulness").n == 2
    assert _only(rows, HUMAN_LABEL, "words").mean == pytest.approx(3.0)


def test_references_have_no_rouge_or_meteor_rows() -> None:
    entries = [_entry("e1", [_judgement()], golden_judges=[_judgement()])]

    rows = result_rows([_run(entries)], JUDGE)

    reference_metrics = {row.metric for row in rows if row.summaries == HUMAN_LABEL}
    assert reference_metrics == {*JUDGE_METRICS, "words"}


def test_an_unusable_reference_judgement_drops_the_reference_from_the_judge_metrics_only() -> None:
    entries = [
        _entry("e1", [_judgement()], golden_judges=[_judgement(faithfulness=0.5)]),
        _entry("e2", [_judgement()], golden_judges=[_errored()]),
        _entry("e3", [_judgement()], golden_judges=[]),
    ]

    rows = result_rows([_run(entries)], JUDGE)

    assert _only(rows, HUMAN_LABEL, "faithfulness").n == 1
    assert _only(rows, HUMAN_LABEL, "words").n == 3


def test_a_reference_is_counted_once_per_set_entry_however_many_runs_share_it() -> None:
    def entries() -> list[EvaluationRunEntryResponse]:
        return [
            _entry("e1", [_judgement()], golden_judges=[_judgement(faithfulness=0.2)]),
            _entry("e2", [_judgement()], golden_judges=[_judgement(faithfulness=0.6)]),
        ]

    runs = [
        _run(entries(), model=MODEL_A, run_id="run-1"),
        _run(entries(), model=MODEL_B, run_id="run-2"),
        _run(entries(), model=MODEL_A, run_id="run-3"),
    ]

    rows = result_rows(runs, JUDGE)

    faithfulness = _only(rows, HUMAN_LABEL, "faithfulness")
    assert faithfulness.n == 2
    assert faithfulness.mean == pytest.approx(0.4)
    assert _only(rows, HUMAN_LABEL, "words").n == 2
    assert _only(rows, MODEL_A, "faithfulness").n == 4


def test_a_reference_counts_even_when_the_generator_failed_on_its_entry() -> None:
    entries = [
        _entry(
            "e1",
            [_judgement()],
            ai_summary="a b c",
            golden_summary="a b c d",
            golden_judges=[_judgement(faithfulness=0.4)],
        ),
        _entry(
            "e2",
            ai_summary=None,
            golden_summary="a b",
            golden_judges=[_judgement(faithfulness=0.8)],
        ),
    ]

    rows = result_rows([_run(entries)], JUDGE)

    assert _only(rows, MODEL_A, "words").n == 1
    assert _only(rows, MODEL_A, "faithfulness").n == 1
    assert _only(rows, HUMAN_LABEL, "words").n == 2
    assert _only(rows, HUMAN_LABEL, "words").mean == pytest.approx(3.0)
    assert _only(rows, HUMAN_LABEL, "faithfulness").n == 2
    assert _only(rows, HUMAN_LABEL, "faithfulness").mean == pytest.approx(0.6)


def test_a_reference_failed_in_one_run_is_counted_once_via_the_run_that_succeeded() -> None:
    failed = _entry(
        "e1", ai_summary=None, golden_judges=[_judgement(faithfulness=0.2)], golden_summary="a b"
    )
    succeeded = _entry(
        "e1",
        [_judgement()],
        golden_judges=[_judgement(faithfulness=0.2)],
        golden_summary="a b",
    )
    runs = [
        _run([failed], model=MODEL_A, run_id="run-1"),
        _run([succeeded], model=MODEL_B, run_id="run-2"),
    ]

    rows = result_rows(runs, JUDGE)

    assert _only(rows, HUMAN_LABEL, "faithfulness").n == 1
    assert _only(rows, HUMAN_LABEL, "words").n == 1


def test_a_reference_of_an_entry_that_failed_in_every_run_still_counts_once() -> None:
    def failed_entry() -> EvaluationRunEntryResponse:
        return _entry("e1", ai_summary=None, golden_judges=[_judgement(faithfulness=0.5)])

    runs = [
        _run([failed_entry()], model=MODEL_A, run_id="run-1"),
        _run([failed_entry()], model=MODEL_B, run_id="run-2"),
    ]

    rows = result_rows(runs, JUDGE)

    assert _only(rows, HUMAN_LABEL, "faithfulness").n == 1
    assert _only(rows, HUMAN_LABEL, "words").n == 1


def test_the_same_entry_id_in_two_sets_gives_two_references() -> None:
    runs = [
        _run(
            [_entry("e1", [_judgement()], golden_judges=[_judgement(faithfulness=0.2)])],
            set_name=SET_CNN,
            run_id="run-1",
        ),
        _run(
            [_entry("e1", [_judgement()], golden_judges=[_judgement(faithfulness=0.8)])],
            set_name=SET_GUMSUM,
            run_id="run-2",
        ),
    ]

    rows = result_rows(runs, JUDGE)

    assert _only(rows, HUMAN_LABEL, "faithfulness", SET_CNN).mean == pytest.approx(0.2)
    assert _only(rows, HUMAN_LABEL, "faithfulness", SET_GUMSUM).mean == pytest.approx(0.8)
    pooled = _only(rows, HUMAN_LABEL, "faithfulness", "all")
    assert pooled.n == 2
    assert pooled.mean == pytest.approx(0.5)


# ---------------------------------------------------------------- Opus sets


def _opus_run(model: str = MODEL_A, run_id: str = "run-opus") -> RunWithEntries:
    entries = [
        _entry(
            "e1",
            [_judgement(faithfulness=0.1)],
            ai_summary="opus words here now",
            golden_summary="gold gold",
            golden_judges=[_judgement(faithfulness=0.9)],
        )
    ]
    return _run(entries, set_name=f"{OPUS_PREFIX}{SET_CNN}", model=model, run_id=run_id)


def test_opus_set_references_are_labelled_golden_opus_under_the_matching_e3_set_name() -> None:
    rows = result_rows([_opus_run()], JUDGE)

    faithfulness = _only(rows, OPUS_LABEL, "faithfulness", SET_CNN)
    assert faithfulness.mean == pytest.approx(0.9)
    assert faithfulness.n == 1
    assert _only(rows, OPUS_LABEL, "words", SET_CNN).mean == pytest.approx(2.0)
    assert _only(rows, OPUS_LABEL, "faithfulness", "all").n == 1


def test_no_row_is_reported_under_an_opus_prefixed_set_name() -> None:
    rows = result_rows([_opus_run()], JUDGE)

    assert rows
    assert [row for row in rows if row.set_name.startswith(OPUS_PREFIX)] == []


def test_ai_rows_of_runs_on_opus_sets_are_not_reported() -> None:
    opus_only_model = "openrouter:gen/only-on-opus"

    rows = result_rows([_opus_run(model=opus_only_model)], JUDGE)

    assert [row for row in rows if row.summaries == opus_only_model] == []
    assert {row.summaries for row in rows} == {OPUS_LABEL}


def test_opus_and_human_references_of_one_set_are_reported_side_by_side() -> None:
    human_run = _run(
        [_entry("e1", [_judgement()], golden_judges=[_judgement(faithfulness=0.3)])],
        set_name=SET_CNN,
        run_id="run-human",
    )

    rows = result_rows([human_run, _opus_run()], JUDGE)

    assert _only(rows, HUMAN_LABEL, "faithfulness", SET_CNN).mean == pytest.approx(0.3)
    assert _only(rows, OPUS_LABEL, "faithfulness", SET_CNN).mean == pytest.approx(0.9)
    assert _only(rows, MODEL_A, "faithfulness", SET_CNN).mean == pytest.approx(1.0)


# ---------------------------------------------------------------- confidence interval


def test_a_single_summary_has_no_confidence_interval() -> None:
    rows = result_rows([_run([_entry("e1", [_judgement(faithfulness=0.7)])])], JUDGE)

    faithfulness = _only(rows, MODEL_A, "faithfulness")
    assert faithfulness.n == 1
    assert faithfulness.mean == pytest.approx(0.7)
    assert (faithfulness.ci_low, faithfulness.ci_high) == (None, None)


def test_the_interval_of_two_or_more_summaries_brackets_the_mean() -> None:
    entries = [
        _entry(f"e{index}", [_judgement(faithfulness=value)])
        for index, value in enumerate([0.0, 1.0, 0.0, 1.0, 1.0, 0.0])
    ]

    rows = result_rows([_run(entries)], JUDGE)

    faithfulness = _only(rows, MODEL_A, "faithfulness")
    assert faithfulness.n == 6
    assert faithfulness.mean == pytest.approx(0.5)
    assert faithfulness.ci_low is not None
    assert faithfulness.ci_high is not None
    assert 0.0 <= faithfulness.ci_low <= faithfulness.mean <= faithfulness.ci_high <= 1.0
    assert faithfulness.ci_low < faithfulness.ci_high


def test_two_summaries_are_enough_for_an_interval() -> None:
    entries = [
        _entry("e1", [_judgement(faithfulness=0.2)]),
        _entry("e2", [_judgement(faithfulness=0.8)]),
    ]

    rows = result_rows([_run(entries)], JUDGE)

    faithfulness = _only(rows, MODEL_A, "faithfulness")
    assert faithfulness.ci_low is not None
    assert faithfulness.ci_high is not None
    assert faithfulness.ci_low <= faithfulness.mean <= faithfulness.ci_high


def test_identical_values_give_a_degenerate_interval_at_the_mean() -> None:
    entries = [_entry(f"e{index}", [_judgement(faithfulness=0.6)]) for index in range(5)]

    rows = result_rows([_run(entries)], JUDGE)

    faithfulness = _only(rows, MODEL_A, "faithfulness")
    assert faithfulness.ci_low == pytest.approx(0.6)
    assert faithfulness.ci_high == pytest.approx(0.6)


def test_a_more_spread_out_sample_gets_a_wider_interval() -> None:
    def interval_width(values: list[float]) -> float:
        entries = [
            _entry(f"e{index}", [_judgement(faithfulness=value)])
            for index, value in enumerate(values)
        ]
        row = _only(result_rows([_run(entries)], JUDGE), MODEL_A, "faithfulness")
        assert row.ci_low is not None
        assert row.ci_high is not None
        return row.ci_high - row.ci_low

    tight = interval_width([0.48, 0.52, 0.50, 0.49, 0.51, 0.50])
    spread = interval_width([0.0, 1.0, 0.0, 1.0, 0.0, 1.0])

    assert spread > tight


def test_the_result_is_the_same_on_every_call() -> None:
    entries = [
        _entry(f"e{index}", [_judgement(faithfulness=value)])
        for index, value in enumerate([0.1, 0.9, 0.3, 0.7, 0.2, 1.0, 0.0])
    ]
    runs = [_run(entries)]

    assert result_rows(runs, JUDGE) == result_rows(runs, JUDGE)


def test_the_pooled_all_row_has_an_interval_over_the_pooled_summaries() -> None:
    runs = [
        _run(
            [_entry(f"e{i}", [_judgement(faithfulness=0.0)]) for i in range(3)],
            set_name=SET_CNN,
            run_id="run-1",
        ),
        _run(
            [_entry(f"e{i}", [_judgement(faithfulness=1.0)]) for i in range(3)],
            set_name=SET_GUMSUM,
            run_id="run-2",
        ),
    ]

    rows = result_rows(runs, JUDGE)

    pooled = _only(rows, MODEL_A, "faithfulness", "all")
    assert pooled.n == 6
    assert pooled.mean == pytest.approx(0.5)
    assert pooled.ci_low is not None
    assert pooled.ci_high is not None
    assert pooled.ci_low < 0.5 < pooled.ci_high
    per_set = _only(rows, MODEL_A, "faithfulness", SET_CNN)
    assert (per_set.ci_low, per_set.ci_high) == (pytest.approx(0.0), pytest.approx(0.0))


# ---------------------------------------------------------------- write_results


def _sample_rows() -> list[ResultRow]:
    runs = [
        _run(
            [
                _entry("e1", [_judgement(faithfulness=0.25)], golden_judges=[_judgement()]),
                _entry("e2", [_judgement(faithfulness=0.25)], golden_judges=[_judgement()]),
            ],
            set_name=SET_CNN,
            run_id="run-1",
        ),
        _run(
            [
                _entry("e1", [_judgement(faithfulness=0.75)], golden_judges=[_judgement()]),
                _entry("e2", [_judgement(faithfulness=0.75)], golden_judges=[_judgement()]),
            ],
            set_name=SET_GUMSUM,
            run_id="run-2",
        ),
    ]
    return result_rows(runs, JUDGE)


def test_write_results_writes_both_files_into_the_data_dir_and_returns_their_paths(
    tmp_path: Path,
) -> None:
    markdown_path, csv_path = write_results(tmp_path, _sample_rows())

    assert markdown_path == tmp_path / "e3_results.md"
    assert csv_path == tmp_path / "e3_results.csv"
    assert markdown_path.read_text("utf-8").strip()
    assert csv_path.read_text("utf-8").strip()


def test_the_csv_has_a_header_of_the_result_row_fields_and_one_line_per_row(
    tmp_path: Path,
) -> None:
    rows = _sample_rows()

    _, csv_path = write_results(tmp_path, rows)

    with csv_path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        written = list(reader)
        assert reader.fieldnames == [field.name for field in dataclasses.fields(ResultRow)]
    assert len(written) == len(rows)
    assert {(line["set_name"], line["summaries"], line["metric"]) for line in written} == {
        (row.set_name, row.summaries, row.metric) for row in rows
    }


def test_the_csv_carries_the_mean_and_n_of_each_row(tmp_path: Path) -> None:
    rows = _sample_rows()

    _, csv_path = write_results(tmp_path, rows)

    with csv_path.open(encoding="utf-8", newline="") as handle:
        written = {
            (line["set_name"], line["summaries"], line["metric"]): line
            for line in csv.DictReader(handle)
        }
    line = written[(SET_CNN, MODEL_A, "faithfulness")]
    assert float(line["mean"]) == pytest.approx(0.25)
    assert int(line["n"]) == 2


def test_the_markdown_has_a_section_per_metric_naming_every_summaries_label_and_set(
    tmp_path: Path,
) -> None:
    markdown_path, _ = write_results(tmp_path, _sample_rows())

    markdown = markdown_path.read_text("utf-8")
    for metric in ("faithfulness", "completeness", "conciseness", "coherence", "words"):
        assert metric in markdown
    for name in (MODEL_A, HUMAN_LABEL, SET_CNN, SET_GUMSUM, "all"):
        assert name in markdown


def test_the_markdown_puts_the_mean_and_n_of_each_set_in_the_line_of_the_summaries_label(
    tmp_path: Path,
) -> None:
    markdown_path, _ = write_results(tmp_path, _sample_rows())

    lines = [line for line in markdown_path.read_text("utf-8").splitlines() if MODEL_A in line]

    # one table per metric, so one line of MODEL_A for each of the nine metrics
    assert len(lines) == len(METRICS)
    faithfulness_line = next(line for line in lines if "0.25" in line and "0.75" in line)
    assert "0.5" in faithfulness_line  # the pooled "all" column

"""Final E3 results table: summary quality per generator model and evaluation set, judged by one judge, with n and a bootstrap confidence interval."""

import csv
import dataclasses
from collections.abc import Callable
from pathlib import Path

import pytest

from app.schemas.evaluation_run_api import EvaluationRunEntryResponse, EvaluationRunResponse
from app.schemas.evaluation_set_api import EvaluationSetEntryImport, EvaluationSetExportResponse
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
from calibration import e3_results
from calibration.compare_judges import RunWithEntries
from calibration.e3_results import (
    JUDGE_METRICS,
    METRICS,
    REFERENCE_METRICS,
    ResultRow,
    result_rows,
)

JUDGE = "openrouter:tencent/hy4-flash"
OTHER_JUDGE = "openrouter:deepseek/deepseek-v4-pro"
MODEL_A = "openrouter:gen/model-a"
MODEL_B = "openrouter:gen/model-b"
SET_CNN = "e3-cnn_dailymail-50"
SET_GUMSUM = "e3-gumsum-50"
OPUS_PREFIX = "e3-opus-"
HUMAN_LABEL = "golden (human)"
OPUS_LABEL = "golden (Opus)"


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
    rows: list[ResultRow], summary_source: str, metric: str, set_name: str = SET_CNN
) -> ResultRow | None:
    found = [
        row
        for row in rows
        if (row.summary_source, row.metric, row.set_name) == (summary_source, metric, set_name)
    ]
    assert len(found) <= 1, f"duplicate rows for {summary_source} / {metric} / {set_name}"
    return found[0] if found else None


def _only(
    rows: list[ResultRow], summary_source: str, metric: str, set_name: str = SET_CNN
) -> ResultRow:
    row = _row(rows, summary_source, metric, set_name)
    assert row is not None, f"no row for {summary_source} / {metric} / {set_name}"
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

    assert [row for row in rows if row.metric == "meteor" and row.summary_source == MODEL_A] == []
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

    assert [row for row in rows if row.summary_source == MODEL_A] == []


def test_ai_rows_carry_only_known_metrics() -> None:
    rows = result_rows([_run([_entry("e1", [_judgement()])])], JUDGE)

    assert {row.metric for row in rows} <= set(METRICS)
    assert {row.metric for row in rows if row.summary_source == MODEL_A} == set(METRICS)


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


def test_every_summary_source_and_metric_pair_has_an_all_row() -> None:
    runs = [
        _run([_entry("e1", [_judgement()])], set_name=SET_CNN, model=MODEL_A, run_id="run-1"),
        _run([_entry("e1", [_judgement()])], set_name=SET_GUMSUM, model=MODEL_B, run_id="run-2"),
    ]

    rows = result_rows(runs, JUDGE)

    pairs = {(row.summary_source, row.metric) for row in rows if row.set_name != "all"}
    pairs_with_all = {(row.summary_source, row.metric) for row in rows if row.set_name == "all"}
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

    reference_metrics = {row.metric for row in rows if row.summary_source == HUMAN_LABEL}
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


def _opus_set_name(human_set_name: str = SET_CNN, spec_name: str = "e3", count: int = 50) -> str:
    """The name opus_sets.build_sets gives the Opus set of a human set: e3-opus-<spec>-<set>-<count>."""
    set_name = human_set_name.removeprefix("e3-").rsplit("-", 1)[0]
    return f"{OPUS_PREFIX}{spec_name}-{set_name}-{count}"


def _opus_label(spec_name: str) -> str:
    return OPUS_LABEL if spec_name == "e3" else f"golden (Opus, {spec_name})"


def _opus_run(
    model: str = MODEL_A,
    run_id: str = "run-opus",
    set_name: str = SET_CNN,
    spec_name: str = "e3",
    count: int = 50,
) -> RunWithEntries:
    entries = [
        _entry(
            "e1",
            [_judgement(faithfulness=0.1)],
            ai_summary="opus words here now",
            golden_summary="gold gold",
            golden_judges=[_judgement(faithfulness=0.9)],
        )
    ]
    return _run(
        entries,
        set_name=_opus_set_name(set_name, spec_name, count),
        model=model,
        run_id=run_id,
    )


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

    assert [row for row in rows if row.summary_source == opus_only_model] == []
    assert {row.summary_source for row in rows} == {OPUS_LABEL}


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


@pytest.mark.parametrize(
    ("spec_name", "count"),
    [("e3", 50), ("facts", 48), ("key_points", 12), ("one_sentence", 50)],
)
def test_opus_references_of_any_spec_are_reported_under_the_human_set_name(
    spec_name: str, count: int
) -> None:
    rows = result_rows([_opus_run(spec_name=spec_name, count=count)], JUDGE)

    faithfulness = _only(rows, _opus_label(spec_name), "faithfulness", SET_CNN)
    assert faithfulness.mean == pytest.approx(0.9)
    assert {row.set_name for row in rows} == {SET_CNN, "all"}


def test_opus_references_of_two_specs_of_one_set_get_separate_rows_each_with_its_own_n() -> None:
    facts = _opus_run(spec_name="facts", count=48, run_id="run-facts")
    topics = [
        _opus_run(spec_name="topics", count=50, run_id="run-topics"),
        _opus_run(spec_name="topics", count=50, run_id="run-topics-2"),
    ]

    rows = result_rows([facts, *topics], JUDGE)

    assert {row.set_name for row in rows} == {SET_CNN, "all"}
    assert {row.summary_source for row in rows} == {
        "golden (Opus, facts)",
        "golden (Opus, topics)",
    }
    assert _only(rows, "golden (Opus, facts)", "faithfulness", SET_CNN).n == 1
    assert _only(rows, "golden (Opus, topics)", "faithfulness", SET_CNN).n == 1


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


# ---------------------------------------------------------------- metric constants


def test_metrics_are_the_judge_then_reference_metrics_then_words() -> None:
    assert JUDGE_METRICS == ("faithfulness", "completeness", "conciseness", "coherence")
    assert REFERENCE_METRICS == ("rouge1", "rouge2", "rougeL", "meteor")
    assert METRICS == (*JUDGE_METRICS, *REFERENCE_METRICS, "words")


# ---------------------------------------------------------------- full-sources rows

OPUS_GENERATOR = "openrouter:gen/opus-run"
FULL_SOURCES_SUFFIX = " (full sources)"
ALL_FULL_SOURCES = "all (full sources)"


def _url(entry_id: str) -> str:
    return f"doc://{entry_id}"


def _scored_entry(
    entry_id: str, faithfulness: float, golden_faithfulness: float | None = None
) -> EvaluationRunEntryResponse:
    golden_judges = (
        None if golden_faithfulness is None else [_judgement(faithfulness=golden_faithfulness)]
    )
    return _entry(entry_id, [_judgement(faithfulness=faithfulness)], golden_judges=golden_judges)


def _opus_run_of(
    entries: list[EvaluationRunEntryResponse],
    set_name: str = SET_CNN,
    run_id: str = "run-opus",
    spec_name: str = "e3",
    count: int = 50,
) -> RunWithEntries:
    return _run(
        entries,
        set_name=_opus_set_name(set_name, spec_name, count),
        model=OPUS_GENERATOR,
        run_id=run_id,
    )


def _export_entry(url: str, input_words: int, reference_words: int) -> EvaluationSetEntryImport:
    return EvaluationSetEntryImport(
        input_text=" ".join(["word"] * input_words),
        golden_summary=" ".join(["ref"] * reference_words),
        title="T",
        url=url,
    )


def test_fragment_inputs_are_the_entries_whose_reference_outgrows_the_input_text() -> None:
    evaluation_sets = [
        EvaluationSetExportResponse(
            name=SET_CNN,
            language="en",
            entries=[
                _export_entry(_url("whole"), input_words=100, reference_words=50),
                _export_entry(_url("fragment"), input_words=100, reference_words=51),
            ],
        ),
        EvaluationSetExportResponse(
            name=SET_GUMSUM,
            language="en",
            entries=[_export_entry(_url("fragment"), input_words=10, reference_words=6)],
        ),
    ]

    fragment_inputs = e3_results.fragment_inputs_of(evaluation_sets)

    assert fragment_inputs == {(SET_CNN, _url("fragment")), (SET_GUMSUM, _url("fragment"))}


def test_an_entry_without_a_reference_is_not_a_fragment_input() -> None:
    entry = EvaluationSetEntryImport(input_text="one two", golden_summary=None, title="T", url="u")
    evaluation_set = EvaluationSetExportResponse(name=SET_CNN, language="en", entries=[entry])

    assert e3_results.fragment_inputs_of([evaluation_set]) == frozenset()


def test_without_fragment_inputs_the_rows_are_the_same_and_have_no_full_sources_rows() -> None:
    runs = [
        _run([_scored_entry("e1", 0.2, 0.5), _scored_entry("e2", 0.6, 0.7)]),
        _opus_run_of([_scored_entry("e1", 0.1, 0.9)]),
    ]

    rows = result_rows(runs, JUDGE, fragment_inputs=frozenset())

    assert rows == result_rows(runs, JUDGE)
    assert [row for row in rows if "(full sources)" in row.set_name] == []


def test_a_fragment_input_is_left_out_of_the_full_sources_row_of_an_ai_summary_source() -> None:
    entries = [_scored_entry("e1", 0.2), _scored_entry("e2", 0.4), _scored_entry("e3", 0.9)]
    fragment_inputs = frozenset({(SET_CNN, _url("e3"))})

    rows = result_rows([_run(entries)], JUDGE, fragment_inputs=fragment_inputs)

    full = _only(rows, MODEL_A, "faithfulness", f"{SET_CNN}{FULL_SOURCES_SUFFIX}")
    assert full.n == 2
    assert full.mean == pytest.approx(0.3)


def test_the_plain_rows_keep_the_fragment_inputs() -> None:
    entries = [_scored_entry("e1", 0.2), _scored_entry("e2", 0.4), _scored_entry("e3", 0.9)]
    fragment_inputs = frozenset({(SET_CNN, _url("e3"))})

    rows = result_rows([_run(entries)], JUDGE, fragment_inputs=fragment_inputs)

    plain = _only(rows, MODEL_A, "faithfulness", SET_CNN)
    assert plain.n == 3
    assert plain.mean == pytest.approx(0.5)
    assert _only(rows, MODEL_A, "faithfulness", "all").n == 3


def test_a_full_sources_row_exists_for_every_metric_of_the_summary_source() -> None:
    entries = [_scored_entry("e1", 0.2), _scored_entry("e2", 0.4)]
    fragment_inputs = frozenset({(SET_CNN, _url("e2"))})

    rows = result_rows([_run(entries)], JUDGE, fragment_inputs=fragment_inputs)

    full_set = f"{SET_CNN}{FULL_SOURCES_SUFFIX}"
    assert {
        row.metric for row in rows if row.set_name == full_set and row.summary_source == MODEL_A
    } == set(METRICS)
    assert _only(rows, MODEL_A, "words", full_set).n == 1


def test_a_full_sources_row_with_one_summary_has_no_interval() -> None:
    entries = [_scored_entry("e1", 0.2), _scored_entry("e2", 0.4)]
    fragment_inputs = frozenset({(SET_CNN, _url("e2"))})

    rows = result_rows([_run(entries)], JUDGE, fragment_inputs=fragment_inputs)

    full = _only(rows, MODEL_A, "faithfulness", f"{SET_CNN}{FULL_SOURCES_SUFFIX}")
    assert (full.ci_low, full.ci_high) == (None, None)


def test_a_fragment_input_is_left_out_of_the_full_sources_row_of_the_human_golden() -> None:
    entries = [
        _scored_entry("e1", 0.5, golden_faithfulness=0.2),
        _scored_entry("e2", 0.5, golden_faithfulness=0.4),
        _scored_entry("e3", 0.5, golden_faithfulness=0.9),
    ]
    fragment_inputs = frozenset({(SET_CNN, _url("e3"))})

    rows = result_rows([_run(entries)], JUDGE, fragment_inputs=fragment_inputs)

    full_set = f"{SET_CNN}{FULL_SOURCES_SUFFIX}"
    assert _only(rows, HUMAN_LABEL, "faithfulness", full_set).n == 2
    assert _only(rows, HUMAN_LABEL, "faithfulness", full_set).mean == pytest.approx(0.3)
    assert _only(rows, HUMAN_LABEL, "words", full_set).n == 2
    assert _only(rows, HUMAN_LABEL, "faithfulness", SET_CNN).n == 3


def test_a_fragment_input_is_left_out_of_the_full_sources_row_of_the_opus_golden() -> None:
    opus_entries = [
        _scored_entry("e1", 0.5, golden_faithfulness=0.1),
        _scored_entry("e2", 0.5, golden_faithfulness=0.3),
        _scored_entry("e3", 0.5, golden_faithfulness=0.8),
    ]
    fragment_inputs = frozenset({(SET_CNN, _url("e3"))})

    rows = result_rows([_opus_run_of(opus_entries)], JUDGE, fragment_inputs=fragment_inputs)

    full = _only(rows, OPUS_LABEL, "faithfulness", f"{SET_CNN}{FULL_SOURCES_SUFFIX}")
    assert full.n == 2
    assert full.mean == pytest.approx(0.2)
    assert _only(rows, OPUS_LABEL, "faithfulness", SET_CNN).n == 3


def test_the_full_sources_row_of_a_reference_counts_it_once_however_many_runs_share_it() -> None:
    def entries() -> list[EvaluationRunEntryResponse]:
        return [
            _scored_entry("e1", 0.5, golden_faithfulness=0.2),
            _scored_entry("e2", 0.5, golden_faithfulness=0.4),
            _scored_entry("e3", 0.5, golden_faithfulness=0.9),
        ]

    runs = [
        _run(entries(), model=MODEL_A, run_id="run-1"),
        _run(entries(), model=MODEL_B, run_id="run-2"),
    ]
    fragment_inputs = frozenset({(SET_CNN, _url("e3"))})

    rows = result_rows(runs, JUDGE, fragment_inputs=fragment_inputs)

    full_set = f"{SET_CNN}{FULL_SOURCES_SUFFIX}"
    assert _only(rows, HUMAN_LABEL, "faithfulness", full_set).n == 2
    assert _only(rows, MODEL_A, "faithfulness", full_set).n == 2


def test_a_set_without_a_fragment_input_gets_no_full_sources_rows() -> None:
    runs = [
        _run(
            [_scored_entry("e1", 0.2), _scored_entry("e2", 0.4)], set_name=SET_CNN, run_id="run-1"
        ),
        _run(
            [_scored_entry("e1", 0.6), _scored_entry("e2", 0.8)],
            set_name=SET_GUMSUM,
            run_id="run-2",
        ),
    ]
    fragment_inputs = frozenset({(SET_CNN, _url("e2"))})

    rows = result_rows(runs, JUDGE, fragment_inputs=fragment_inputs)

    assert [row for row in rows if row.set_name == f"{SET_GUMSUM}{FULL_SOURCES_SUFFIX}"] == []
    assert _row(rows, MODEL_A, "faithfulness", f"{SET_CNN}{FULL_SOURCES_SUFFIX}") is not None


def test_a_fragment_input_of_one_set_does_not_touch_the_same_url_in_another_set() -> None:
    runs = [
        _run(
            [_scored_entry("e1", 0.2), _scored_entry("e2", 0.4)], set_name=SET_CNN, run_id="run-1"
        ),
        _run(
            [_scored_entry("e1", 0.6), _scored_entry("e2", 0.8)],
            set_name=SET_GUMSUM,
            run_id="run-2",
        ),
    ]
    fragment_inputs = frozenset({(SET_GUMSUM, _url("e1"))})

    rows = result_rows(runs, JUDGE, fragment_inputs=fragment_inputs)

    assert _only(rows, MODEL_A, "faithfulness", f"{SET_GUMSUM}{FULL_SOURCES_SUFFIX}").n == 1
    assert [row for row in rows if row.set_name == f"{SET_CNN}{FULL_SOURCES_SUFFIX}"] == []


def test_the_all_full_sources_row_pools_the_full_view_of_every_set() -> None:
    # CNN keeps 2 of 3 summaries (0.0, 0.0); GUMSUM has no fragment input and contributes both (1.0, 1.0)
    runs = [
        _run(
            [_scored_entry("e1", 0.0), _scored_entry("e2", 0.0), _scored_entry("e3", 1.0)],
            set_name=SET_CNN,
            run_id="run-1",
        ),
        _run(
            [_scored_entry("e1", 1.0), _scored_entry("e2", 1.0)],
            set_name=SET_GUMSUM,
            run_id="run-2",
        ),
    ]
    fragment_inputs = frozenset({(SET_CNN, _url("e3"))})

    rows = result_rows(runs, JUDGE, fragment_inputs=fragment_inputs)

    pooled_full = _only(rows, MODEL_A, "faithfulness", ALL_FULL_SOURCES)
    assert pooled_full.n == 4
    assert pooled_full.mean == pytest.approx(0.5)
    pooled = _only(rows, MODEL_A, "faithfulness", "all")
    assert pooled.n == 5
    assert pooled.mean == pytest.approx(0.6)


def test_the_all_full_sources_row_covers_references_too() -> None:
    entries = [
        _scored_entry("e1", 0.5, golden_faithfulness=0.2),
        _scored_entry("e2", 0.5, golden_faithfulness=0.4),
        _scored_entry("e3", 0.5, golden_faithfulness=0.9),
    ]
    fragment_inputs = frozenset({(SET_CNN, _url("e3"))})

    rows = result_rows([_run(entries)], JUDGE, fragment_inputs=fragment_inputs)

    pooled_full = _only(rows, HUMAN_LABEL, "faithfulness", ALL_FULL_SOURCES)
    assert pooled_full.n == 2
    assert pooled_full.mean == pytest.approx(0.3)


# ---------------------------------------------------------------- paired rows


def _paired(
    rows: list[e3_results.PairedRow],
    first_source: str,
    second_source: str,
    metric: str,
    set_name: str = "all",
) -> e3_results.PairedRow | None:
    found = [
        row
        for row in rows
        if (row.set_name, row.first_source, row.second_source, row.metric)
        == (set_name, first_source, second_source, metric)
    ]
    assert len(found) <= 1, f"duplicate rows for {first_source} / {second_source} / {metric}"
    return found[0] if found else None


def _only_paired(
    rows: list[e3_results.PairedRow],
    first_source: str,
    second_source: str,
    metric: str,
    set_name: str = "all",
) -> e3_results.PairedRow:
    row = _paired(rows, first_source, second_source, metric, set_name)
    assert row is not None, f"no row for {first_source} / {second_source} / {metric} / {set_name}"
    return row


def _two_models_run(
    faithfulness_a: list[float], faithfulness_b: list[float], set_name: str = SET_CNN
) -> list[RunWithEntries]:
    return [
        _run(
            [_scored_entry(f"e{i}", value) for i, value in enumerate(faithfulness_a, start=1)],
            set_name=set_name,
            model=MODEL_A,
            run_id=f"run-a-{set_name}",
        ),
        _run(
            [_scored_entry(f"e{i}", value) for i, value in enumerate(faithfulness_b, start=1)],
            set_name=set_name,
            model=MODEL_B,
            run_id=f"run-b-{set_name}",
        ),
    ]


def test_the_mean_difference_is_the_mean_of_first_minus_second_per_entry() -> None:
    runs = _two_models_run([0.8, 0.6], [0.4, 0.4])

    rows = e3_results.paired_rows(runs, JUDGE)

    faithfulness = _only_paired(rows, MODEL_B, MODEL_A, "faithfulness")
    assert faithfulness.mean_difference == pytest.approx(-0.3)
    assert faithfulness.n == 2


def test_a_pair_is_reported_once_with_the_model_before_the_golden_and_models_in_reverse_order() -> (
    None
):
    runs = _two_models_run([0.8, 0.6], [0.4, 0.4])
    runs[0] = _run(
        [_scored_entry("e1", 0.8, 0.9), _scored_entry("e2", 0.6, 0.7)],
        model=MODEL_A,
        run_id="run-a-golden",
    )

    rows = e3_results.paired_rows(runs, JUDGE)

    faithfulness_pairs = [
        (row.first_source, row.second_source) for row in rows if row.metric == "faithfulness"
    ]
    assert sorted(faithfulness_pairs) == sorted(
        [(MODEL_A, HUMAN_LABEL), (MODEL_B, HUMAN_LABEL), (MODEL_B, MODEL_A)]
    )


def test_only_entries_where_both_sources_have_a_value_count() -> None:
    runs = [
        _run(
            [_scored_entry("e1", 0.8), _scored_entry("e2", 0.6), _scored_entry("e3", 0.1)],
            model=MODEL_A,
            run_id="run-a",
        ),
        _run(
            [_scored_entry("e1", 0.4), _scored_entry("e2", 0.4)],
            model=MODEL_B,
            run_id="run-b",
        ),
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    faithfulness = _only_paired(rows, MODEL_B, MODEL_A, "faithfulness")
    assert faithfulness.n == 2
    assert faithfulness.mean_difference == pytest.approx(-0.3)


def test_a_missing_meteor_drops_the_entry_from_the_meteor_pair_only() -> None:
    runs = [
        _run(
            [
                _entry("e1", [_judgement()], cross=_cross(rouge1=0.5, meteor=0.5)),
                _entry("e2", [_judgement()], cross=_cross(rouge1=0.7, meteor=None)),
            ],
            model=MODEL_A,
            run_id="run-a",
        ),
        _run(
            [
                _entry("e1", [_judgement()], cross=_cross(rouge1=0.3, meteor=0.1)),
                _entry("e2", [_judgement()], cross=_cross(rouge1=0.3, meteor=0.2)),
            ],
            model=MODEL_B,
            run_id="run-b",
        ),
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    meteor = _only_paired(rows, MODEL_B, MODEL_A, "meteor")
    assert meteor.n == 1
    assert meteor.mean_difference == pytest.approx(-0.4)
    rouge1 = _only_paired(rows, MODEL_B, MODEL_A, "rouge1")
    assert rouge1.n == 2
    assert rouge1.mean_difference == pytest.approx(-0.3)


@pytest.mark.parametrize(
    "unusable",
    [_errored, _without_fact_level, _without_coherence],
    ids=["error", "no-fact-level", "no-coherence"],
)
def test_an_unusable_judgement_drops_the_entry_from_every_judge_metric_pair_but_not_from_rouge(
    unusable: Callable[[], SummaryJudgement],
) -> None:
    runs = [
        _run(
            [_entry("e1", [_judgement(faithfulness=0.8)]), _entry("e2", [unusable()])],
            model=MODEL_A,
            run_id="run-a",
        ),
        _run(
            [_entry("e1", [_judgement(faithfulness=0.4)]), _entry("e2", [_judgement()])],
            model=MODEL_B,
            run_id="run-b",
        ),
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    for metric in JUDGE_METRICS:
        assert _only_paired(rows, MODEL_B, MODEL_A, metric).n == 1
    assert _only_paired(rows, MODEL_B, MODEL_A, "faithfulness").mean_difference == pytest.approx(
        -0.4
    )
    assert _only_paired(rows, MODEL_B, MODEL_A, "rouge1").n == 2


def test_judgements_of_other_judge_models_are_ignored_in_pairs() -> None:
    runs = [
        _run(
            [
                _entry(
                    "e1", [_judgement(OTHER_JUDGE, faithfulness=0.0), _judgement(faithfulness=0.8)]
                )
            ],
            model=MODEL_A,
            run_id="run-a",
        ),
        _run([_entry("e1", [_judgement(faithfulness=0.5)])], model=MODEL_B, run_id="run-b"),
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    assert _only_paired(rows, MODEL_B, MODEL_A, "faithfulness").mean_difference == pytest.approx(
        -0.3
    )


def test_pairs_cover_judge_and_reference_metrics_but_not_words() -> None:
    runs = _two_models_run([0.8, 0.6], [0.4, 0.4])

    rows = e3_results.paired_rows(runs, JUDGE)

    assert {row.metric for row in rows} == {*JUDGE_METRICS, *REFERENCE_METRICS}


def test_a_golden_source_has_no_rouge_or_meteor_pair() -> None:
    runs = [
        _run(
            [_scored_entry("e1", 0.8, golden_faithfulness=0.9)],
            model=MODEL_A,
            run_id="run-a",
        )
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    golden_pairs = [row for row in rows if HUMAN_LABEL in (row.first_source, row.second_source)]
    assert {row.metric for row in golden_pairs} == set(JUDGE_METRICS)
    assert _only_paired(
        rows, MODEL_A, HUMAN_LABEL, "faithfulness"
    ).mean_difference == pytest.approx(-0.1)


def test_a_pair_without_a_shared_entry_has_no_row() -> None:
    runs = [
        _run([_scored_entry("e1", 0.8)], set_name=SET_CNN, model=MODEL_A, run_id="run-a"),
        _run([_scored_entry("e1", 0.4)], set_name=SET_GUMSUM, model=MODEL_B, run_id="run-b"),
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    assert [
        row for row in rows if {row.first_source, row.second_source} == {MODEL_A, MODEL_B}
    ] == []


def test_the_same_entry_id_in_two_sets_is_two_separate_entries_in_the_pooled_pair() -> None:
    runs = [
        *_two_models_run([0.6], [0.4], set_name=SET_CNN),
        *_two_models_run([0.9], [0.5], set_name=SET_GUMSUM),
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    faithfulness = _only_paired(rows, MODEL_B, MODEL_A, "faithfulness")
    assert faithfulness.n == 2
    assert faithfulness.mean_difference == pytest.approx(-0.3)


def test_paired_rows_are_reported_for_the_pooled_all_set_only() -> None:
    runs = [
        *_two_models_run([0.6, 0.7], [0.4, 0.4], set_name=SET_CNN),
        *_two_models_run([0.9, 0.8], [0.5, 0.5], set_name=SET_GUMSUM),
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    assert rows
    assert {row.set_name for row in rows} == {"all"}


def test_the_model_summary_pairs_with_the_human_golden_of_the_same_entry() -> None:
    runs = [
        _run(
            [_scored_entry("e1", 0.7, golden_faithfulness=0.9), _scored_entry("e2", 0.5, 0.3)],
            model=MODEL_A,
            run_id="run-a",
        )
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    pair = _only_paired(rows, MODEL_A, HUMAN_LABEL, "faithfulness")
    assert pair.n == 2
    assert pair.mean_difference == pytest.approx(0.0)  # (0.9 - 0.7 + 0.3 - 0.5) / 2


def test_the_model_summary_pairs_with_the_opus_golden_of_the_same_url_across_set_names() -> None:
    runs = [
        _run(
            [_scored_entry("e1", 0.7), _scored_entry("e2", 0.5)],
            model=MODEL_A,
            run_id="run-a",
        ),
        _opus_run_of([_scored_entry("e1", 0.1, 0.9), _scored_entry("e2", 0.1, 0.8)]),
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    pair = _only_paired(rows, MODEL_A, OPUS_LABEL, "faithfulness")
    assert pair.n == 2
    assert pair.mean_difference == pytest.approx(-0.25)  # (0.7 - 0.9 + 0.5 - 0.8) / 2


def test_the_opus_and_the_human_golden_of_one_entry_are_paired() -> None:
    runs = [
        _run([_scored_entry("e1", 0.7, golden_faithfulness=0.6)], model=MODEL_A, run_id="run-a"),
        _opus_run_of([_scored_entry("e1", 0.1, golden_faithfulness=0.9)]),
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    pair = _only_paired(rows, OPUS_LABEL, HUMAN_LABEL, "faithfulness")
    assert pair.n == 1
    assert pair.mean_difference == pytest.approx(0.3)


def test_the_model_summary_pairs_with_the_opus_golden_of_a_preset_spec_set() -> None:
    runs = [
        _run([_scored_entry("e1", 0.7), _scored_entry("e2", 0.5)], model=MODEL_A, run_id="run-a"),
        _opus_run_of(
            [_scored_entry("e1", 0.1, 0.9), _scored_entry("e2", 0.1, 0.8)],
            spec_name="facts",
            count=48,
        ),
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    pair = _only_paired(rows, MODEL_A, "golden (Opus, facts)", "faithfulness")
    assert pair.n == 2
    assert pair.mean_difference == pytest.approx(-0.25)


def test_opus_goldens_of_two_specs_of_one_set_are_paired_with_the_model_and_with_each_other() -> (
    None
):
    runs = [
        _run([_scored_entry("e1", 0.7)], model=MODEL_A, run_id="run-a"),
        _opus_run_of([_scored_entry("e1", 0.1, 0.9)], spec_name="facts", count=48, run_id="r-f"),
        _opus_run_of([_scored_entry("e1", 0.1, 0.6)], spec_name="topics", run_id="r-t"),
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    facts_with_model = _only_paired(rows, MODEL_A, "golden (Opus, facts)", "faithfulness")
    assert facts_with_model.mean_difference == pytest.approx(-0.2)
    topics_with_model = _only_paired(rows, MODEL_A, "golden (Opus, topics)", "faithfulness")
    assert topics_with_model.mean_difference == pytest.approx(0.1)
    facts_with_topics = _only_paired(
        rows, "golden (Opus, facts)", "golden (Opus, topics)", "faithfulness"
    )
    assert facts_with_topics.mean_difference == pytest.approx(0.3)


def test_summaries_of_runs_on_opus_sets_are_not_a_paired_source() -> None:
    runs = [
        _run([_scored_entry("e1", 0.7)], model=MODEL_A, run_id="run-a"),
        _opus_run_of([_scored_entry("e1", 0.1, golden_faithfulness=0.9)]),
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    sources = {row.first_source for row in rows} | {row.second_source for row in rows}
    assert OPUS_GENERATOR not in sources


def test_a_golden_shared_by_several_runs_is_paired_once_without_error() -> None:
    def entries(faithfulness: float) -> list[EvaluationRunEntryResponse]:
        return [
            _scored_entry("e1", faithfulness, golden_faithfulness=0.5),
            _scored_entry("e2", faithfulness, golden_faithfulness=0.5),
        ]

    runs = [
        _run(entries(0.9), model=MODEL_A, run_id="run-a"),
        _run(entries(0.3), model=MODEL_B, run_id="run-b"),
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    assert _only_paired(rows, MODEL_A, HUMAN_LABEL, "faithfulness").n == 2
    assert _only_paired(rows, MODEL_B, HUMAN_LABEL, "faithfulness").n == 2


def test_a_golden_of_an_entry_the_generator_failed_on_is_still_paired() -> None:
    runs = [
        _run(
            [
                _scored_entry("e1", 0.5, golden_faithfulness=0.6),
                _entry("e2", ai_summary=None, golden_judges=[_judgement(faithfulness=0.8)]),
            ],
            model=MODEL_A,
            run_id="run-a",
        ),
        _opus_run_of(
            [
                _scored_entry("e1", 0.5, golden_faithfulness=0.9),
                _scored_entry("e2", 0.5, golden_faithfulness=0.4),
            ]
        ),
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    pair = _only_paired(rows, OPUS_LABEL, HUMAN_LABEL, "faithfulness")
    assert pair.n == 2
    assert pair.mean_difference == pytest.approx(-0.05)  # (0.9 - 0.6 + 0.4 - 0.8) / 2


def test_two_summaries_of_one_source_on_one_entry_raise_a_value_error() -> None:
    runs = [
        _run([_scored_entry("e1", 0.8)], model=MODEL_A, run_id="run-1"),
        _run([_scored_entry("e1", 0.6)], model=MODEL_A, run_id="run-2"),
        _run([_scored_entry("e1", 0.4)], model=MODEL_B, run_id="run-3"),
    ]

    with pytest.raises(ValueError):
        e3_results.paired_rows(runs, JUDGE)


def test_two_runs_of_one_model_on_different_entries_of_a_set_are_both_paired() -> None:
    runs = [
        _run([_scored_entry("e1", 0.8)], model=MODEL_A, run_id="run-1"),
        _run([_scored_entry("e2", 0.6)], model=MODEL_A, run_id="run-2"),
        _run(
            [_scored_entry("e1", 0.4), _scored_entry("e2", 0.4)],
            model=MODEL_B,
            run_id="run-3",
        ),
    ]

    rows = e3_results.paired_rows(runs, JUDGE)

    assert _only_paired(rows, MODEL_B, MODEL_A, "faithfulness").n == 2


def test_a_paired_difference_of_one_entry_has_no_interval() -> None:
    rows = e3_results.paired_rows(_two_models_run([0.8], [0.3]), JUDGE)

    faithfulness = _only_paired(rows, MODEL_B, MODEL_A, "faithfulness")
    assert faithfulness.n == 1
    assert (faithfulness.ci_low, faithfulness.ci_high) == (None, None)


def test_the_interval_of_two_or_more_differences_brackets_the_mean_difference() -> None:
    runs = _two_models_run([0.9, 0.2, 0.8, 0.1, 0.7, 0.3], [0.5, 0.5, 0.5, 0.5, 0.5, 0.5])

    rows = e3_results.paired_rows(runs, JUDGE)

    faithfulness = _only_paired(rows, MODEL_B, MODEL_A, "faithfulness")
    assert faithfulness.n == 6
    assert faithfulness.ci_low is not None
    assert faithfulness.ci_high is not None
    assert faithfulness.ci_low <= faithfulness.mean_difference <= faithfulness.ci_high
    assert faithfulness.ci_low < faithfulness.ci_high


def test_a_constant_paired_difference_gives_a_degenerate_interval() -> None:
    runs = _two_models_run([0.9, 0.7, 0.5, 0.3], [0.7, 0.5, 0.3, 0.1])

    rows = e3_results.paired_rows(runs, JUDGE)

    faithfulness = _only_paired(rows, MODEL_B, MODEL_A, "faithfulness")
    assert faithfulness.mean_difference == pytest.approx(-0.2)
    assert faithfulness.ci_low == pytest.approx(-0.2)
    assert faithfulness.ci_high == pytest.approx(-0.2)


def test_the_interval_follows_the_spread_of_the_paired_differences_not_of_the_scores() -> None:
    # both sources swing between 0 and 1, but their difference is always 0.1
    runs = _two_models_run([0.1, 1.0, 0.1, 1.0], [0.0, 0.9, 0.0, 0.9])

    rows = e3_results.paired_rows(runs, JUDGE)

    faithfulness = _only_paired(rows, MODEL_B, MODEL_A, "faithfulness")
    assert faithfulness.ci_low == pytest.approx(-0.1)
    assert faithfulness.ci_high == pytest.approx(-0.1)


def test_paired_rows_are_the_same_on_every_call() -> None:
    runs = _two_models_run([0.9, 0.2, 0.8, 0.1], [0.5, 0.4, 0.3, 0.6])

    assert e3_results.paired_rows(runs, JUDGE) == e3_results.paired_rows(runs, JUDGE)


def test_without_fragment_inputs_there_is_no_full_sources_pair() -> None:
    runs = _two_models_run([0.9, 0.2], [0.5, 0.4])

    rows = e3_results.paired_rows(runs, JUDGE, frozenset())

    assert {row.set_name for row in rows} == {"all"}


def test_the_all_full_sources_pair_leaves_out_fragment_input_entries_and_the_all_pair_keeps_them() -> (
    None
):
    runs = _two_models_run([0.9, 0.1, 0.5], [0.5, 0.5, 0.5])
    fragment_inputs = frozenset({(SET_CNN, _url("e2"))})

    rows = e3_results.paired_rows(runs, JUDGE, fragment_inputs=fragment_inputs)

    assert {row.set_name for row in rows} == {"all", ALL_FULL_SOURCES}
    everything = _only_paired(rows, MODEL_B, MODEL_A, "faithfulness", "all")
    assert everything.n == 3
    assert everything.mean_difference == pytest.approx(0.0)
    full = _only_paired(rows, MODEL_B, MODEL_A, "faithfulness", ALL_FULL_SOURCES)
    assert full.n == 2
    assert full.mean_difference == pytest.approx(-0.2)


def test_the_all_full_sources_pair_leaves_out_a_fragment_input_entry_of_the_goldens_too() -> None:
    runs = [
        _run(
            [_scored_entry("e1", 0.5, golden_faithfulness=0.6), _scored_entry("e2", 0.5, 0.2)],
            model=MODEL_A,
            run_id="run-a",
        ),
        _opus_run_of([_scored_entry("e1", 0.5, 0.9), _scored_entry("e2", 0.5, 0.1)]),
    ]
    fragment_inputs = frozenset({(SET_CNN, _url("e2"))})

    rows = e3_results.paired_rows(runs, JUDGE, fragment_inputs=fragment_inputs)

    full = _only_paired(rows, OPUS_LABEL, HUMAN_LABEL, "faithfulness", ALL_FULL_SOURCES)
    assert full.n == 1
    assert full.mean_difference == pytest.approx(0.3)


# ---------------------------------------------------------------- write_results


def _sample_runs() -> list[RunWithEntries]:
    return [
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


def _sample_rows() -> list[ResultRow]:
    return result_rows(_sample_runs(), JUDGE)


def _sample_paired_rows() -> list[e3_results.PairedRow]:
    # the model's faithfulness 0.75 against the human golden's 1.0 on the only entry: a difference of -0.25
    runs = [
        _run(
            [_entry("e1", [_judgement(faithfulness=0.75)], golden_judges=[_judgement()])],
            run_id="run-1",
        )
    ]
    return e3_results.paired_rows(runs, JUDGE)


def _write_samples(data_dir: Path) -> list[Path]:
    return e3_results.write_results(data_dir, _sample_rows(), _sample_paired_rows())


def test_write_results_writes_four_files_into_the_data_dir_and_returns_their_paths(
    tmp_path: Path,
) -> None:
    paths = _write_samples(tmp_path)

    expected = {
        tmp_path / "e3_results.md",
        tmp_path / "e3_results.csv",
        tmp_path / "e3_paired.md",
        tmp_path / "e3_paired.csv",
    }
    assert len(paths) == 4
    assert set(paths) == expected
    for path in expected:
        assert path.read_text("utf-8").strip()


def test_the_results_csv_has_a_header_of_the_result_row_fields_and_one_line_per_row(
    tmp_path: Path,
) -> None:
    rows = _sample_rows()

    e3_results.write_results(tmp_path, rows, _sample_paired_rows())

    with (tmp_path / "e3_results.csv").open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        written = list(reader)
        assert reader.fieldnames == [field.name for field in dataclasses.fields(ResultRow)]
    assert reader.fieldnames is not None
    assert "summary_source" in reader.fieldnames
    assert len(written) == len(rows)
    assert {(line["set_name"], line["summary_source"], line["metric"]) for line in written} == {
        (row.set_name, row.summary_source, row.metric) for row in rows
    }


def test_the_results_csv_carries_the_mean_and_n_of_each_row(tmp_path: Path) -> None:
    _write_samples(tmp_path)

    with (tmp_path / "e3_results.csv").open(encoding="utf-8", newline="") as handle:
        written = {
            (line["set_name"], line["summary_source"], line["metric"]): line
            for line in csv.DictReader(handle)
        }
    line = written[(SET_CNN, MODEL_A, "faithfulness")]
    assert float(line["mean"]) == pytest.approx(0.25)
    assert int(line["n"]) == 2


def test_the_results_csv_has_the_full_sources_rows(tmp_path: Path) -> None:
    fragment_inputs = frozenset({(SET_CNN, _url("e2"))})
    rows = result_rows(_sample_runs(), JUDGE, fragment_inputs=fragment_inputs)

    e3_results.write_results(tmp_path, rows, _sample_paired_rows())

    with (tmp_path / "e3_results.csv").open(encoding="utf-8", newline="") as handle:
        set_names = {line["set_name"] for line in csv.DictReader(handle)}
    assert {f"{SET_CNN}{FULL_SOURCES_SUFFIX}", ALL_FULL_SOURCES} <= set_names


def test_the_results_markdown_has_a_section_per_metric_naming_every_summary_source_and_set(
    tmp_path: Path,
) -> None:
    _write_samples(tmp_path)

    markdown = (tmp_path / "e3_results.md").read_text("utf-8")
    for metric in ("faithfulness", "completeness", "conciseness", "coherence", "words"):
        assert metric in markdown
    for name in (MODEL_A, HUMAN_LABEL, SET_CNN, SET_GUMSUM, "all"):
        assert name in markdown


def test_the_results_markdown_puts_the_mean_and_n_of_each_set_in_the_line_of_the_summary_source(
    tmp_path: Path,
) -> None:
    _write_samples(tmp_path)

    lines = [
        line
        for line in (tmp_path / "e3_results.md").read_text("utf-8").splitlines()
        if MODEL_A in line
    ]

    # one table per metric, so one line of MODEL_A for each of the nine metrics
    assert len(lines) == len(METRICS)
    faithfulness_line = next(line for line in lines if "0.25" in line and "0.75" in line)
    assert "0.5" in faithfulness_line  # the pooled "all" column


def test_the_paired_csv_has_a_header_of_the_paired_row_fields_and_one_line_per_row(
    tmp_path: Path,
) -> None:
    paired = _sample_paired_rows()

    e3_results.write_results(tmp_path, _sample_rows(), paired)

    with (tmp_path / "e3_paired.csv").open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        written = list(reader)
        assert reader.fieldnames == [
            field.name for field in dataclasses.fields(e3_results.PairedRow)
        ]
    assert len(paired) > 0
    assert len(written) == len(paired)
    assert {
        (line["set_name"], line["first_source"], line["second_source"], line["metric"])
        for line in written
    } == {(row.set_name, row.first_source, row.second_source, row.metric) for row in paired}


def test_the_paired_csv_carries_the_mean_difference_and_n_of_each_row(tmp_path: Path) -> None:
    _write_samples(tmp_path)

    with (tmp_path / "e3_paired.csv").open(encoding="utf-8", newline="") as handle:
        written = {
            (line["first_source"], line["second_source"], line["metric"]): line
            for line in csv.DictReader(handle)
        }
    line = written[(MODEL_A, HUMAN_LABEL, "faithfulness")]
    assert float(line["mean_difference"]) == pytest.approx(-0.25)
    assert int(line["n"]) == 1


def test_the_paired_markdown_names_each_pair_and_its_mean_difference(tmp_path: Path) -> None:
    _write_samples(tmp_path)

    markdown = (tmp_path / "e3_paired.md").read_text("utf-8")

    assert HUMAN_LABEL in markdown
    assert MODEL_A in markdown
    assert "faithfulness" in markdown
    assert "0.25" in markdown


# ---------------------------------------------------------------- pair orientation


def _first_and_second(runs: list[RunWithEntries]) -> tuple[str, str]:
    rows = [row for row in e3_results.paired_rows(runs, JUDGE) if row.metric == "faithfulness"]
    assert len(rows) == 1
    return rows[0].first_source, rows[0].second_source


def _run_of(model: str, run_id: str) -> RunWithEntries:
    return _run([_scored_entry("e1", 0.5)], model=model, run_id=run_id)


def test_a_model_comes_before_a_golden_in_a_pair() -> None:
    runs = [_run([_scored_entry("e1", 0.7, golden_faithfulness=0.9)], run_id="run-a")]

    assert _first_and_second(runs) == (MODEL_A, HUMAN_LABEL)


def test_a_model_comes_before_the_opus_golden_though_golden_sorts_earlier_alphabetically() -> None:
    runs = [
        _run([_scored_entry("e1", 0.7)], model="ollama:qwen3.8:27b", run_id="run-a"),
        _opus_run_of([_scored_entry("e1", 0.1, golden_faithfulness=0.9)]),
    ]

    assert _first_and_second(runs) == ("ollama:qwen3.8:27b", OPUS_LABEL)


def test_the_mean_difference_of_a_model_golden_pair_is_model_minus_golden() -> None:
    runs = [_run([_scored_entry("e1", 0.7, golden_faithfulness=0.9)], run_id="run-a")]

    row = _only_paired(e3_results.paired_rows(runs, JUDGE), MODEL_A, HUMAN_LABEL, "faithfulness")

    assert row.mean_difference == pytest.approx(-0.2)


def test_of_two_models_the_later_in_alphabetical_order_is_first() -> None:
    runs = [
        _run_of("ollama:qwen3.5:0.8b", "run-small"),
        _run_of("ollama:qwen3.8:27b", "run-large"),
    ]

    assert _first_and_second(runs) == ("ollama:qwen3.8:27b", "ollama:qwen3.5:0.8b")


def test_a_model_name_extended_with_a_suffix_comes_before_the_plain_name() -> None:
    runs = [
        _run_of("ollama:qwen3.8:27b", "run-plain"),
        _run_of("ollama:qwen3.8:27b-thinking", "run-thinking"),
    ]

    assert _first_and_second(runs) == ("ollama:qwen3.8:27b-thinking", "ollama:qwen3.8:27b")


def test_a_model_of_a_later_provider_comes_first() -> None:
    runs = [
        _run_of("ollama:qwen3.8:27b", "run-ollama"),
        _run_of("openrouter:deepseek/deepseek-v4-pro-0813", "run-openrouter"),
    ]

    assert _first_and_second(runs) == (
        "openrouter:deepseek/deepseek-v4-pro-0813",
        "ollama:qwen3.8:27b",
    )


def test_of_two_goldens_the_earlier_in_alphabetical_order_is_first() -> None:
    runs = [
        _run([_scored_entry("e1", 0.5, golden_faithfulness=0.6)], run_id="run-a"),
        _opus_run_of([_scored_entry("e1", 0.5, golden_faithfulness=0.9)]),
    ]
    rows = [row for row in e3_results.paired_rows(runs, JUDGE) if row.metric == "faithfulness"]
    golden_pairs = [row for row in rows if row.first_source.startswith("golden")]

    assert [(row.first_source, row.second_source) for row in golden_pairs] == [
        (OPUS_LABEL, HUMAN_LABEL)
    ]


def test_opus_goldens_are_ordered_plain_then_spec_then_human() -> None:
    runs = [
        _run([_scored_entry("e1", 0.5, golden_faithfulness=0.6)], run_id="run-a"),
        _opus_run_of([_scored_entry("e1", 0.5, golden_faithfulness=0.9)]),
        _opus_run_of(
            [_scored_entry("e1", 0.5, golden_faithfulness=0.8)],
            spec_name="key_points",
            count=12,
            run_id="run-kp",
        ),
    ]
    rows = e3_results.paired_rows(runs, JUDGE)

    for first, second in [
        (OPUS_LABEL, "golden (Opus, key_points)"),
        ("golden (Opus, key_points)", HUMAN_LABEL),
        (OPUS_LABEL, HUMAN_LABEL),
    ]:
        assert _paired(rows, first, second, "faithfulness") is not None
        assert _paired(rows, second, first, "faithfulness") is None


def test_the_paired_markdown_header_states_the_orientation_rule(tmp_path: Path) -> None:
    _write_samples(tmp_path)

    markdown = (tmp_path / "e3_paired.md").read_text("utf-8")
    header = markdown.split("\n## ", 1)[0].lower()

    assert "reverse alphabetical" in header
    assert "golden" in header

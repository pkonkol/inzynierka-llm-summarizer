"""Comparison of two judges over finished runs: paired verdicts, the disagreement sample for the author, and a judge's preference for its own model."""

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest

from app.core.config import settings
from app.schemas.evaluation_run_api import EvaluationRunEntryResponse, EvaluationRunResponse
from app.schemas.judges import (
    AlignmentJudgement,
    CoherenceJudgement,
    CoherenceResult,
    FactLevelResult,
    FactLevelScores,
    FaithfulnessJudgement,
    KeyfactMatch,
    SentenceFaithfulness,
    SummaryJudgement,
)
from app.schemas.usage import UsageMetadata
from app.services import calibration_files as files
from app.services.metrics.fact_level_judges import MAIN_JUDGE, SECOND_JUDGE
from calibration import compare_judges
from calibration.compare_judges import (
    PairedAtom,
    RunWithEntries,
    paired_atoms,
    sample_disagreements,
    self_preference,
)

Metric = Literal["faithfulness", "carries key fact", "key fact present", "coherence"]
FIRST = MAIN_JUDGE.model_id()
SECOND = SECOND_JUDGE.model_id()
THIRD = "openrouter:other/unknown-model"
API_URL = "http://api.test"
RESEARCH_API = "/api/v1/research"
SOURCE_TEXT = "Alpha rose. Beta fell. Gamma held."
FILE_NAME_OF_REPORT = "judge_comparison_e3_smoke.md"
FILE_NAME_OF_DISAGREEMENTS = "disagreements.json"


# ---------------------------------------------------------------- builders


def _judgement(
    judge_id: str,
    faithful: list[bool],
    keyfacts: list[tuple[bool, list[int]]] | None = None,
    coherent: bool = True,
) -> SummaryJudgement:
    """One judge's verdicts: per sentence faithful, per key fact (present, sentences carrying it)."""
    return SummaryJudgement(
        judge_model=judge_id,
        sentences=[f"Sentence {index}." for index in range(len(faithful))],
        fact_level=FactLevelResult(
            scores=FactLevelScores(
                faithfulness=1.0,
                completeness=1.0,
                conciseness=1.0,
                has_repetition=False,
                repeated_sentence_indices=[],
            ),
            faithfulness=FaithfulnessJudgement(
                sentences=[
                    SentenceFaithfulness(
                        sentence_index=index, faithful=value, error_type=None, reason="r"
                    )
                    for index, value in enumerate(faithful)
                ]
            ),
            alignment=AlignmentJudgement(
                keyfacts=[
                    KeyfactMatch(keyfact_index=index, present=present, sentence_indices=carriers)
                    for index, (present, carriers) in enumerate(keyfacts or [])
                ]
            ),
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


def _unusable(judge_id: str) -> SummaryJudgement:
    return SummaryJudgement(
        judge_model=judge_id,
        fact_level=None,
        coherence=None,
        summarization_metric=None,
        error="judge answered with garbage",
    )


def _entry(
    entry_id: str,
    ai_judges: list[SummaryJudgement],
    golden_judges: list[SummaryJudgement] | None = None,
    status: str = "completed",
    keyfacts: list[str] | None = None,
) -> EvaluationRunEntryResponse:
    completed = status == "completed"
    summary_sentences = ai_judges[0].sentences if ai_judges else []
    return EvaluationRunEntryResponse.model_validate(
        {
            "entry_id": entry_id,
            "title": entry_id,
            "url": f"doc://{entry_id}",
            "golden_summary": "Golden summary.",
            "golden_judges": [judge.model_dump(mode="json") for judge in golden_judges or []],
            "keyfacts": None if keyfacts is None else {"keyfacts": keyfacts, "model": SECOND},
            "ai_summary": " ".join(summary_sentences) or "AI summary." if completed else None,
            "ai_metrics": {
                "summary": {"char_count": 10, "flesch_kincaid_grade": 1.0, "length_ratio": 0.3},
                "judges": [judge.model_dump(mode="json") for judge in ai_judges],
            }
            if completed
            else None,
            "status": status,
        }
    )


def _run(
    run_id: str = "run-1",
    set_name: str = "set-1",
    model: str = "openrouter:gen/model-a",
    aggregates: list[dict] | None = None,
) -> EvaluationRunResponse:
    provider, name = model.split(":", 1)
    return EvaluationRunResponse.model_validate(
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
            "entry_count": 1,
            "judge_aggregates": aggregates or [],
        }
    )


def _run_with(
    entries: list[EvaluationRunEntryResponse],
    run_id: str = "run-1",
    set_name: str = "set-1",
    model: str = "openrouter:gen/model-a",
) -> RunWithEntries:
    return RunWithEntries(run=_run(run_id=run_id, set_name=set_name, model=model), entries=entries)


def _both_judged(
    first: list[bool],
    second: list[bool],
    first_keyfacts: list[tuple[bool, list[int]]] | None = None,
    second_keyfacts: list[tuple[bool, list[int]]] | None = None,
    first_coherent: bool = True,
    second_coherent: bool = True,
) -> list[SummaryJudgement]:
    return [
        _judgement(FIRST, first, first_keyfacts, first_coherent),
        _judgement(SECOND, second, second_keyfacts, second_coherent),
    ]


def _of(atoms: list[PairedAtom], metric: str, origin: str = "ai") -> list[PairedAtom]:
    chosen = [atom for atom in atoms if atom.metric == metric and atom.origin == origin]
    return sorted(chosen, key=lambda atom: (atom.run_id or "", atom.index))


# ---------------------------------------------------------------- paired_atoms


def test_paired_atoms_make_one_faithfulness_atom_per_sentence_with_both_verdicts() -> None:
    judges = _both_judged(first=[True, False, True], second=[True, True, False])
    runs = [_run_with([_entry("e1", judges)])]

    atoms = paired_atoms(runs, FIRST, SECOND)

    assert [(atom.index, atom.first, atom.second) for atom in _of(atoms, "faithfulness")] == [
        (0, True, True),
        (1, False, True),
        (2, True, False),
    ]


def test_paired_atoms_swap_first_and_second_with_the_judges() -> None:
    judges = _both_judged(first=[True, False], second=[False, False])
    runs = [_run_with([_entry("e1", judges)])]

    atoms = paired_atoms(runs, SECOND, FIRST)

    assert [(atom.first, atom.second) for atom in _of(atoms, "faithfulness")] == [
        (False, True),
        (False, False),
    ]


def test_paired_atoms_match_judges_by_model_not_by_position() -> None:
    judges = list(reversed(_both_judged(first=[True, False], second=[False, False])))
    runs = [_run_with([_entry("e1", judges)])]

    atoms = paired_atoms(runs, FIRST, SECOND)

    assert [(atom.first, atom.second) for atom in _of(atoms, "faithfulness")] == [
        (True, False),
        (False, False),
    ]


def test_paired_atoms_make_a_carries_key_fact_atom_per_sentence_from_present_key_facts() -> None:
    judges = _both_judged(
        first=[True, True, True],
        second=[True, True, True],
        # key fact 1 is absent, so its sentence 2 does not count as carrying anything
        first_keyfacts=[(True, [0]), (False, [2])],
        second_keyfacts=[(True, [0, 1]), (True, [2])],
    )
    runs = [_run_with([_entry("e1", judges)])]

    atoms = paired_atoms(runs, FIRST, SECOND)

    assert [(atom.index, atom.first, atom.second) for atom in _of(atoms, "carries key fact")] == [
        (0, True, True),
        (1, False, True),
        (2, False, True),
    ]


def test_paired_atoms_make_one_key_fact_present_atom_per_key_fact() -> None:
    judges = _both_judged(
        first=[True],
        second=[True],
        first_keyfacts=[(True, [0]), (False, []), (True, [0])],
        second_keyfacts=[(True, [0]), (True, [0]), (False, [])],
    )
    runs = [_run_with([_entry("e1", judges)])]

    atoms = paired_atoms(runs, FIRST, SECOND)

    assert [(atom.index, atom.first, atom.second) for atom in _of(atoms, "key fact present")] == [
        (0, True, True),
        (1, False, True),
        (2, True, False),
    ]


def test_paired_atoms_make_one_coherence_atom_per_summary_at_index_zero() -> None:
    judges = _both_judged(first=[True, True], second=[True, True], second_coherent=False)
    runs = [_run_with([_entry("e1", judges)])]

    atoms = paired_atoms(runs, FIRST, SECOND)

    [coherence] = _of(atoms, "coherence")
    assert (coherence.index, coherence.first, coherence.second) == (0, True, False)


def test_paired_atoms_describe_an_ai_atom_by_its_run_generator_and_set_entry_cluster() -> None:
    judges = _both_judged(first=[True], second=[False])
    runs = [
        _run_with(
            [_entry("e1", judges)],
            run_id="run-7",
            set_name="gumsum",
            model="openrouter:gen/model-a",
        )
    ]

    [atom] = _of(paired_atoms(runs, FIRST, SECOND), "faithfulness")

    assert atom.origin == "ai"
    assert atom.run_id == "run-7"
    assert atom.generator == "openrouter:gen/model-a"
    assert atom.cluster == ("gumsum", "e1")


def test_paired_atoms_describe_a_golden_atom_without_run_or_generator() -> None:
    entry = _entry(
        "e1",
        _both_judged(first=[True], second=[True]),
        golden_judges=_both_judged(first=[True, False], second=[False, False]),
    )
    runs = [_run_with([entry], run_id="run-7", set_name="gumsum")]

    atoms = paired_atoms(runs, FIRST, SECOND)

    golden = _of(atoms, "faithfulness", origin="golden")
    assert [(atom.index, atom.first, atom.second) for atom in golden] == [
        (0, True, False),
        (1, False, False),
    ]
    assert {(atom.run_id, atom.generator, atom.cluster) for atom in golden} == {
        (None, None, ("gumsum", "e1"))
    }


def test_golden_atoms_are_produced_once_per_set_entry_however_many_runs_share_it() -> None:
    def entry() -> EvaluationRunEntryResponse:
        return _entry(
            "e1",
            _both_judged(first=[True], second=[True]),
            golden_judges=_both_judged(first=[True, False, True], second=[True, False, True]),
        )

    runs = [
        _run_with([entry()], run_id="run-1", model="openrouter:gen/model-a"),
        _run_with([entry()], run_id="run-2", model="openrouter:gen/model-b"),
        _run_with([entry()], run_id="run-3", model="openrouter:gen/model-c"),
    ]

    atoms = paired_atoms(runs, FIRST, SECOND)

    assert len(_of(atoms, "faithfulness", origin="golden")) == 3
    assert len(_of(atoms, "coherence", origin="golden")) == 1
    assert len(_of(atoms, "faithfulness", origin="ai")) == 3


def test_golden_atoms_of_the_same_entry_id_in_two_sets_are_kept_apart() -> None:
    def entry() -> EvaluationRunEntryResponse:
        return _entry(
            "e1",
            _both_judged(first=[True], second=[True]),
            golden_judges=_both_judged(first=[True], second=[False]),
        )

    runs = [
        _run_with([entry()], run_id="run-1", set_name="set-a"),
        _run_with([entry()], run_id="run-2", set_name="set-b"),
    ]

    atoms = paired_atoms(runs, FIRST, SECOND)

    golden = _of(atoms, "faithfulness", origin="golden")
    assert {atom.cluster for atom in golden} == {("set-a", "e1"), ("set-b", "e1")}


def test_ai_atoms_of_two_runs_of_one_entry_are_kept_apart_in_one_cluster() -> None:
    judges = _both_judged(first=[True], second=[False])
    runs = [
        _run_with([_entry("e1", judges)], run_id="run-1", model="openrouter:gen/model-a"),
        _run_with([_entry("e1", judges)], run_id="run-2", model="openrouter:gen/model-b"),
    ]

    atoms = paired_atoms(runs, FIRST, SECOND)

    ai = _of(atoms, "faithfulness")
    assert [(atom.run_id, atom.generator) for atom in ai] == [
        ("run-1", "openrouter:gen/model-a"),
        ("run-2", "openrouter:gen/model-b"),
    ]
    assert {atom.cluster for atom in ai} == {("set-1", "e1")}


@pytest.mark.parametrize("unusable_judge", [FIRST, SECOND])
def test_an_ai_summary_with_an_unusable_judgement_from_either_judge_yields_no_ai_atoms(
    unusable_judge: str,
) -> None:
    usable_judge = SECOND if unusable_judge == FIRST else FIRST
    entry = _entry(
        "e1",
        [_unusable(unusable_judge), _judgement(usable_judge, [True, True])],
        golden_judges=_both_judged(first=[True], second=[True]),
    )
    runs = [_run_with([entry])]

    atoms = paired_atoms(runs, FIRST, SECOND)

    assert [atom for atom in atoms if atom.origin == "ai"] == []
    assert len(_of(atoms, "faithfulness", origin="golden")) == 1


def test_a_golden_summary_with_an_unusable_judgement_yields_no_golden_atoms() -> None:
    entry = _entry(
        "e1",
        _both_judged(first=[True], second=[True]),
        golden_judges=[_unusable(FIRST), _judgement(SECOND, [True])],
    )
    runs = [_run_with([entry])]

    atoms = paired_atoms(runs, FIRST, SECOND)

    assert [atom for atom in atoms if atom.origin == "golden"] == []
    assert len(_of(atoms, "faithfulness")) == 1


def test_a_summary_only_one_judge_has_judged_yields_no_atoms() -> None:
    entry = _entry("e1", [_judgement(FIRST, [True, False])])
    runs = [_run_with([entry])]

    assert paired_atoms(runs, FIRST, SECOND) == []


def test_judgements_of_a_third_judge_make_no_atoms() -> None:
    entry = _entry("e1", [*_both_judged(first=[True], second=[True]), _judgement(THIRD, [False])])
    runs = [_run_with([entry])]

    atoms = paired_atoms(runs, FIRST, SECOND)

    assert len(_of(atoms, "faithfulness")) == 1


def test_an_entry_without_an_ai_summary_makes_no_ai_atoms() -> None:
    runs = [_run_with([_entry("e1", [], status="failed")])]

    assert paired_atoms(runs, FIRST, SECOND) == []


# ---------------------------------------------------------------- sample_disagreements


def _atom(
    metric: Metric,
    index: int,
    first: bool,
    second: bool,
    cluster: tuple[str, str] = ("set-1", "e1"),
    run_id: str | None = "run-1",
) -> PairedAtom:
    return PairedAtom(
        metric=metric,
        cluster=cluster,
        origin="ai" if run_id else "golden",
        run_id=run_id,
        generator="openrouter:gen/model-a" if run_id else None,
        index=index,
        first=first,
        second=second,
    )


def _disagreements(metric: str, count: int) -> list[PairedAtom]:
    return [
        _atom(metric, index, True, False, cluster=("set-1", f"e{index}")) for index in range(count)
    ]


def test_sampling_keeps_only_atoms_the_judges_disagree_on() -> None:
    atoms = [
        _atom("faithfulness", 0, True, True),
        _atom("faithfulness", 1, False, False),
        _atom("faithfulness", 2, True, False),
        _atom("key fact present", 0, False, False),
        _atom("key fact present", 1, False, True),
    ]

    sample = sample_disagreements(atoms)

    assert set(sample) == {atoms[2], atoms[4]}


def test_sampling_leaves_out_carries_key_fact_and_coherence_disagreements() -> None:
    atoms = [
        _atom("carries key fact", 0, True, False),
        _atom("coherence", 0, False, True),
        _atom("faithfulness", 0, True, False),
    ]

    sample = sample_disagreements(atoms)

    assert sample == [atoms[2]]


def test_sampling_returns_every_disagreement_when_they_fit_the_limit() -> None:
    atoms = [*_disagreements("faithfulness", 4), *_disagreements("key fact present", 3)]

    sample = sample_disagreements(atoms, limit=120)

    assert len(sample) == 7
    assert set(sample) == set(atoms)


def test_sampling_puts_every_faithfulness_disagreement_ahead_of_key_fact_ones_to_fill_the_limit() -> (
    None
):
    faithfulness = _disagreements("faithfulness", 3)
    key_facts = _disagreements("key fact present", 10)

    sample = sample_disagreements([*key_facts, *faithfulness], limit=5)

    assert len(sample) == 5
    assert set(sample[:3]) == set(faithfulness)
    assert {atom.metric for atom in sample[3:]} == {"key fact present"}
    assert set(sample[3:]) <= set(key_facts)


def test_sampling_draws_faithfulness_down_to_the_limit_when_there_are_more() -> None:
    faithfulness = _disagreements("faithfulness", 30)
    key_facts = _disagreements("key fact present", 5)

    sample = sample_disagreements([*faithfulness, *key_facts], limit=10)

    assert len(sample) == 10
    assert len(set(sample)) == 10
    assert set(sample) <= set(faithfulness)


def test_sampling_never_returns_more_than_the_limit() -> None:
    atoms = [*_disagreements("faithfulness", 200), *_disagreements("key fact present", 200)]

    assert len(sample_disagreements(atoms)) == 120
    assert len(sample_disagreements(atoms, limit=7)) == 7
    assert sample_disagreements(atoms, limit=0) == []


def test_sampling_gives_the_same_sample_for_the_same_seed() -> None:
    atoms = [*_disagreements("faithfulness", 50), *_disagreements("key fact present", 50)]

    first = sample_disagreements(atoms, limit=20, seed=3)
    second = sample_disagreements(atoms, limit=20, seed=3)

    assert first == second


def test_sampling_gives_another_sample_for_another_seed() -> None:
    atoms = _disagreements("faithfulness", 60)

    assert sample_disagreements(atoms, limit=5, seed=0) != sample_disagreements(
        atoms, limit=5, seed=1
    )


# ---------------------------------------------------------------- self_preference

OWN_MODEL = FIRST  # the judge that is also a generator: provider:name of its runs
OTHER_MODEL = "openrouter:qwen/qwen3.8-flash"
CRITERIA = ("faithfulness", "completeness", "conciseness", "coherence")


def _scores(values: tuple[float, float, float, float], compared: int = 10) -> dict:
    faithfulness, completeness, conciseness, coherent_share = values
    return {
        "judged": compared,
        "unusable": 0,
        "compared": compared,
        "faithfulness_mean": faithfulness,
        "completeness_mean": completeness,
        "conciseness_mean": conciseness,
        "repetition_share": 0.0,
        "coherent_share": coherent_share,
        "summarization_metric_mean": None,
    }


def _aggregate(
    judge: str,
    ai: tuple[float, float, float, float],
    golden: tuple[float, float, float, float],
    compared: int = 10,
) -> dict:
    return {
        "judge_model": judge,
        "ai": _scores(ai, compared),
        "golden": _scores(golden, compared),
        "pairwise_judged": 0,
        "pairwise_ai_wins": 0,
        "pairwise_golden_wins": 0,
        "pairwise_ties": 0,
    }


def _by_criterion(rows: list[Any], field: str) -> dict[str, float | None]:
    return {row.criterion: getattr(row, field) for row in rows}


@pytest.fixture
def mixed_runs() -> list[EvaluationRunResponse]:
    """Two runs of the judge's own model with different `compared`, one run of another model, and two unusable runs."""
    wild = (0.0, 0.0, 0.0, 0.0)
    return [
        _run(
            "own-1",
            model=OWN_MODEL,
            aggregates=[
                _aggregate(FIRST, (0.9, 0.8, 0.7, 0.6), (0.8, 0.7, 0.6, 0.5), compared=10),
                _aggregate(SECOND, (0.7, 0.7, 0.5, 0.6), (0.75, 0.6, 0.5, 0.5), compared=10),
            ],
        ),
        _run(
            "own-2",
            model=OWN_MODEL,
            aggregates=[
                _aggregate(FIRST, (0.7, 0.6, 0.5, 0.4), (0.6, 0.5, 0.4, 0.3), compared=40),
                _aggregate(SECOND, (0.7, 0.5, 0.5, 0.5), (0.65, 0.5, 0.3, 0.3), compared=40),
            ],
        ),
        _run(
            "other-1",
            model=OTHER_MODEL,
            aggregates=[
                _aggregate(FIRST, (0.6, 0.6, 0.6, 0.6), (1.0, 1.0, 1.0, 1.0)),
                _aggregate(SECOND, (0.5, 0.4, 0.3, 0.2), wild),
            ],
        ),
        _run(
            "own-only-first-judge",
            model=OWN_MODEL,
            aggregates=[_aggregate(FIRST, (1.0,) * 4, wild)],
        ),
        _run(
            "other-only-second-judge",
            model=OTHER_MODEL,
            aggregates=[_aggregate(SECOND, wild, wild)],
        ),
    ]


def test_self_preference_has_one_row_per_criterion(mixed_runs: list[EvaluationRunResponse]) -> None:
    rows = self_preference(mixed_runs, FIRST, SECOND)

    assert sorted(row.criterion for row in rows) == sorted(CRITERIA)


def test_own_gap_is_the_generator_judges_mean_minus_the_reference_on_its_own_runs(
    mixed_runs: list[EvaluationRunResponse],
) -> None:
    # runs weigh the same whatever their `compared`: (0.9 + 0.7) / 2 - (0.7 + 0.7) / 2 = 0.1
    rows = self_preference(mixed_runs, FIRST, SECOND)

    assert _by_criterion(rows, "own_gap") == pytest.approx(
        {"faithfulness": 0.1, "completeness": 0.1, "conciseness": 0.1, "coherence": -0.05}
    )


def test_golden_gap_is_the_same_difference_on_the_golden_side_of_those_runs(
    mixed_runs: list[EvaluationRunResponse],
) -> None:
    rows = self_preference(mixed_runs, FIRST, SECOND)

    assert _by_criterion(rows, "golden_gap") == pytest.approx(
        {"faithfulness": 0.0, "completeness": 0.05, "conciseness": 0.1, "coherence": 0.0}
    )


def test_difference_in_differences_is_own_gap_minus_golden_gap(
    mixed_runs: list[EvaluationRunResponse],
) -> None:
    rows = self_preference(mixed_runs, FIRST, SECOND)

    assert _by_criterion(rows, "difference_in_differences") == pytest.approx(
        {"faithfulness": 0.1, "completeness": 0.05, "conciseness": 0.0, "coherence": -0.05}
    )


def test_other_models_gap_comes_from_ai_summaries_of_runs_of_other_models(
    mixed_runs: list[EvaluationRunResponse],
) -> None:
    rows = self_preference(mixed_runs, FIRST, SECOND)

    assert _by_criterion(rows, "other_models_gap") == pytest.approx(
        {"faithfulness": 0.1, "completeness": 0.2, "conciseness": 0.3, "coherence": 0.4}
    )


def test_self_preference_without_runs_of_the_judges_own_model_has_no_own_numbers() -> None:
    runs = [
        _run(
            "other-1",
            model=OTHER_MODEL,
            aggregates=[
                _aggregate(FIRST, (0.6,) * 4, (0.6,) * 4),
                _aggregate(SECOND, (0.5,) * 4, (0.5,) * 4),
            ],
        )
    ]

    rows = self_preference(runs, FIRST, SECOND)

    assert len(rows) == 4
    for field in ("own_gap", "golden_gap", "difference_in_differences"):
        assert set(_by_criterion(rows, field).values()) == {None}
    assert _by_criterion(rows, "other_models_gap") == pytest.approx(dict.fromkeys(CRITERIA, 0.1))


def test_self_preference_without_runs_of_other_models_has_no_other_models_gap() -> None:
    runs = [
        _run(
            "own-1",
            model=OWN_MODEL,
            aggregates=[
                _aggregate(FIRST, (0.9,) * 4, (0.8,) * 4),
                _aggregate(SECOND, (0.7,) * 4, (0.75,) * 4),
            ],
        )
    ]

    rows = self_preference(runs, FIRST, SECOND)

    assert set(_by_criterion(rows, "other_models_gap").values()) == {None}
    assert _by_criterion(rows, "own_gap") == pytest.approx(dict.fromkeys(CRITERIA, 0.2))


def test_self_preference_ignores_runs_lacking_either_judges_aggregate() -> None:
    runs = [
        _run(
            "own-only-first-judge",
            model=OWN_MODEL,
            aggregates=[_aggregate(FIRST, (1.0,) * 4, (1.0,) * 4)],
        ),
        _run(
            "other-only-second-judge",
            model=OTHER_MODEL,
            aggregates=[_aggregate(SECOND, (0.0,) * 4, (0.0,) * 4)],
        ),
        _run("no-aggregates", model=OWN_MODEL),
    ]

    rows = self_preference(runs, FIRST, SECOND)

    assert len(rows) == 4
    for field in ("own_gap", "golden_gap", "difference_in_differences", "other_models_gap"):
        assert set(_by_criterion(rows, field).values()) == {None}


# ---------------------------------------------------------------- CLI

RUN_ID = "run-1"
SET_NAME = "set-1"
SET_ID = f"id-{SET_NAME}"


@pytest.fixture
def calibration_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    labels_dir = tmp_path / "labels"
    labels_dir.mkdir()
    monkeypatch.setattr(files, "LABELS_DIR", labels_dir)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(settings, "calibration_data_dir", data_dir)
    return data_dir


@pytest.fixture
def judged_run_served(
    serve_http_sync: Callable[[Callable[[httpx.Request], httpx.Response]], None],
) -> None:
    """One finished run with one entry both judges judged; they disagree on the second sentence and on the first key fact."""
    entry = _entry(
        "e1",
        _both_judged(
            first=[True, False],
            second=[True, True],
            first_keyfacts=[(True, [0])],
            second_keyfacts=[(False, [])],
        ),
        keyfacts=["Alpha rose."],
    )
    run = _run(
        RUN_ID,
        set_name=SET_NAME,
        aggregates=[
            _aggregate(FIRST, (0.5, 0.5, 0.5, 0.5), (0.5, 0.5, 0.5, 0.5)),
            _aggregate(SECOND, (0.6, 0.6, 0.6, 0.6), (0.6, 0.6, 0.6, 0.6)),
        ],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/auth/token":
            return httpx.Response(200, json={"token": "jwt"})
        if path == f"{RESEARCH_API}/runs/{RUN_ID}":
            return httpx.Response(200, json=run.model_dump(mode="json"))
        if path == f"{RESEARCH_API}/runs/{RUN_ID}/entries":
            return httpx.Response(200, json={"entries": [entry.model_dump(mode="json")]})
        if path == f"{RESEARCH_API}/evaluation-sets/{SET_ID}/entries/e1/input-text":
            return httpx.Response(200, json={"entry_id": "e1", "input_text": SOURCE_TEXT})
        return httpx.Response(404, json={"detail": f"unexpected request {path}"})

    serve_http_sync(handler)


def _run_cli(monkeypatch: pytest.MonkeyPatch, *arguments: str) -> None:
    monkeypatch.setattr(
        sys, "argv", ["compare_judges", *arguments, "--runs", RUN_ID, "--api-url", API_URL]
    )
    compare_judges.main()


@pytest.mark.usefixtures("judged_run_served")
def test_the_report_command_writes_the_comparison_naming_both_judges(
    monkeypatch: pytest.MonkeyPatch, calibration_dir: Path
) -> None:
    _run_cli(monkeypatch, "report")

    report = (calibration_dir / FILE_NAME_OF_REPORT).read_text("utf-8")
    assert report.strip()
    assert "hy4-flash" in report
    assert "deepseek-v4-pro" in report


@pytest.mark.usefixtures("judged_run_served")
def test_the_disagreements_command_writes_the_items_to_label(
    monkeypatch: pytest.MonkeyPatch, calibration_dir: Path
) -> None:
    _run_cli(monkeypatch, "disagreements")

    stored = json.loads((calibration_dir / FILE_NAME_OF_DISAGREEMENTS).read_text("utf-8"))
    assert (stored["first_judge"], stored["second_judge"]) == (FIRST, SECOND)
    items = {item["metric"]: item for item in stored["items"]}
    assert set(items) == {"faithfulness", "key fact present"}
    assert len({item["item_id"] for item in stored["items"]}) == 2

    faithfulness = items["faithfulness"]
    assert faithfulness["set_name"] == SET_NAME
    assert faithfulness["entry_id"] == "e1"
    assert faithfulness["origin"] == "ai"
    assert faithfulness["run_id"] == RUN_ID
    assert faithfulness["generator"] == "openrouter:gen/model-a"
    assert faithfulness["source_text"] == SOURCE_TEXT
    assert faithfulness["sentences"] == ["Sentence 0.", "Sentence 1."]
    assert faithfulness["keyfact"] is None
    assert (
        faithfulness["index"],
        faithfulness["first_verdict"],
        faithfulness["second_verdict"],
    ) == (
        1,
        False,
        True,
    )

    key_fact = items["key fact present"]
    assert key_fact["keyfact"] == "Alpha rose."
    assert (key_fact["index"], key_fact["first_verdict"], key_fact["second_verdict"]) == (
        0,
        True,
        False,
    )


@pytest.mark.usefixtures("judged_run_served")
def test_the_disagreements_command_honours_the_limit(
    monkeypatch: pytest.MonkeyPatch, calibration_dir: Path
) -> None:
    _run_cli(monkeypatch, "disagreements", "--limit", "1")

    stored = json.loads((calibration_dir / FILE_NAME_OF_DISAGREEMENTS).read_text("utf-8"))
    assert [item["metric"] for item in stored["items"]] == ["faithfulness"]


@pytest.mark.usefixtures("judged_run_served")
def test_the_disagreements_command_refuses_to_overwrite_an_existing_file(
    monkeypatch: pytest.MonkeyPatch, calibration_dir: Path
) -> None:
    _run_cli(monkeypatch, "disagreements")
    path = calibration_dir / FILE_NAME_OF_DISAGREEMENTS
    before = path.read_bytes()

    with pytest.raises((SystemExit, OSError, ValueError, RuntimeError)) as refusal:
        _run_cli(monkeypatch, "disagreements", "--limit", "1")

    if isinstance(refusal.value, SystemExit):
        assert refusal.value.code
    assert path.read_bytes() == before

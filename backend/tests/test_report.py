# ruff: noqa: RUF001  # an en dash is the range sign in the report
"""Cases cs26-cs31 and review rv4, rv6: judge agreement with the author's labels, the score-by-degree curve, and what a split's report counts."""

import re
from pathlib import Path

import pytest

from app.core.config import Settings
from app.schemas.calibration_api import (
    CalibrationLabels,
    CalibrationSample,
    CalibrationSource,
    CalibrationSummary,
    PairVerdict,
    SentenceLabel,
    SummaryLabels,
)
from app.schemas.judges import (
    AlignmentJudgement,
    CoherenceJudgement,
    CoherenceResult,
    FactLevelResult,
    FactLevelScores,
    FaithfulnessJudgement,
    SentenceFaithfulness,
)
from app.schemas.usage import UsageMetadata
from app.services import calibration_files as files
from app.services.calibration_files import (
    CandidatePredictions,
    JudgedItem,
    Negative,
    NegativeExpectation,
    PairPrediction,
)
from calibration.report import (
    _candidate_section,
    _item_atoms,
    _Truth,
    degree_curve,
    model_family,
    true_positive_and_negative_rates,
    write_report,
)


def test_case_26_rates_from_labels_and_predictions() -> None:
    agreement = true_positive_and_negative_rates(
        [True, True, False, False], [True, False, False, True]
    )

    assert agreement.true_positive_rate == pytest.approx(0.5)
    assert agreement.true_negative_rate == pytest.approx(0.5)
    assert agreement.positives == 2
    assert agreement.negatives == 2


def test_case_27_unclear_labels_are_left_out() -> None:
    agreement = true_positive_and_negative_rates(
        [True, None, False, None], [True, False, False, True]
    )

    assert agreement.true_positive_rate == pytest.approx(1.0)
    assert agreement.true_negative_rate == pytest.approx(1.0)
    assert agreement.positives == 1
    assert agreement.negatives == 1


def test_case_28_subset_without_fails_has_no_true_negative_rate() -> None:
    agreement = true_positive_and_negative_rates([True, True], [True, False])

    assert agreement.true_positive_rate == pytest.approx(0.5)
    assert agreement.true_negative_rate is None
    assert agreement.negatives == 0


def test_case_29_lists_of_different_length_are_rejected() -> None:
    with pytest.raises(ValueError):
        true_positive_and_negative_rates([True, False], [True])


def _negative(negative_id: str, degree: str) -> Negative:
    return Negative(
        negative_id=negative_id,
        base_summary_id="summary-1",
        kind="false_fact",
        degree=degree,
        generator_model="anthropic/claude-sonnet",
        sentences=["Alpha rose."],
        expected=NegativeExpectation(
            sentence_faithful=[False],
            sentence_carries_keyfact=[None],
            keyfact_present=[],
            coherent=True,
            has_repetition=None,
        ),
    )


def test_case_30_mean_score_per_degree_from_lightest_to_whole() -> None:
    negatives = [
        _negative("whole-1", "whole"),
        _negative("half-1", "half"),
        _negative("one-1", "one_sentence"),
        _negative("one-2", "one_sentence"),
        _negative("two-1", "two_sentences"),
    ]
    scores = {"whole-1": 0.0, "half-1": 0.5, "one-1": 0.9, "one-2": 0.7, "two-1": 0.6}

    curve = degree_curve(scores, negatives)

    assert [point.degree for point in curve] == ["one_sentence", "two_sentences", "half", "whole"]
    assert [point.mean_score for point in curve] == pytest.approx([0.8, 0.6, 0.5, 0.0])
    assert [point.negatives for point in curve] == [2, 1, 1, 1]


def test_case_31_negative_without_a_judge_score_is_an_error() -> None:
    negatives = [_negative("one-1", "one_sentence"), _negative("one-2", "one_sentence")]

    with pytest.raises((KeyError, ValueError)):
        degree_curve({"one-1": 0.9}, negatives)


def _source(source_id: str, split: str) -> CalibrationSource:
    return CalibrationSource(
        source_id=source_id,
        set_name="cnn_dailymail",
        language="en",
        entry_id=source_id,
        input_text="Alpha rose.",
        keyfacts=["Alpha rose."],
        keyfacts_approved=True,
        split=split,
    )


def _summary(source_id: str, origin: str) -> CalibrationSummary:
    return CalibrationSummary(
        summary_id=f"{source_id}-{origin}",
        source_id=source_id,
        origin=origin,
        generator_model=None if origin == "golden" else "qwen/qwen3.8-flash",
        processing_strategy=None if origin == "golden" else "direct",
        text="Alpha rose.",
        sentences=["Alpha rose."],
    )


def test_rv4_report_of_a_split_counts_only_its_own_pairs() -> None:
    sample = CalibrationSample(
        sources=[_source("dev-source", "dev"), _source("test-source", "test")],
        summaries=[
            _summary(source_id, origin)
            for source_id in ("dev-source", "test-source")
            for origin in ("golden", "ai")
        ],
    )
    labels = CalibrationLabels(
        pairs={
            source_id: PairVerdict(better_summary_id=f"{source_id}-ai")
            for source_id in ("dev-source", "test-source")
        }
    )
    candidate = CandidatePredictions(
        judge_model="openrouter:deepseek/deepseek-v4-pro-0813",
        prompt_version="v1",
        pairs={
            source_id: PairPrediction(
                source_id=source_id, preferred="ai", score=0.8, consistent=True
            )
            for source_id in ("dev-source", "test-source")
        },
    )

    report = "\n".join(_candidate_section(candidate, "test", sample, labels, []))

    assert "pairs judged 1," in report


def test_rv6_unusable_answer_is_wrong_on_repetition_too() -> None:
    truth = _Truth(
        origin="negative",
        family="anthropic",
        source_id="source-1",
        sentence_faithful=[True],
        sentence_carries_keyfact=[True],
        keyfact_present=[True],
        coherent=True,
        has_repetition=True,
    )
    item = JudgedItem(
        item_id="summary-1-duplicate-one_sentence",
        split="dev",
        origin="negative",
        fact_level=None,
        coherence=None,
        error="unparseable",
    )

    atoms = {atom.metric: atom for atom in _item_atoms(truth, item, "deepseek")}

    assert atoms["no repetition"].label is False
    assert atoms["no repetition"].prediction is True


# ---------------------------------------------------------------- model family of a judge or generator


@pytest.mark.parametrize(
    ("model_id", "expected_family"),
    [
        ("openrouter:deepseek/deepseek-v4.1-flash-1017", "deepseek"),
        ("openrouter:qwen/qwen3.8-flash", "qwen"),
        ("openrouter:z-ai/glm-5.3-flash", "z-ai"),
        ("openrouter:openai/gpt-oss-120b", "openai"),
        ("openrouter:google/gemma-4-26b-a4b-it", "google"),
        ("gemini:gemma-4-31b-it", "google"),
        ("gemini:gemini-4-hydrogen", "google"),
        ("claude-code:claude-opus-5-5", "claude-code"),
    ],
)
def test_model_family_of_a_hosted_model_is_its_vendor(model_id: str, expected_family: str) -> None:
    assert model_family(model_id) == expected_family


@pytest.mark.parametrize(
    ("model_id", "expected_family"),
    [
        ("ollama:gemma4:26b", "google"),
        ("ollama:gemma4:26b-thinking", "google"),
        ("ollama:gemma4:e2b", "google"),
        ("ollama:qwen3.5:0.8b", "qwen"),
        ("ollama:qwen3.8:27b-thinking", "qwen"),
        ("ollama:gpt-oss:20b", "openai"),
        ("ollama:muse-glimmer:30b", "meta"),
        ("ollama:mimo-v2.6:9b", "xiaomi"),
    ],
)
def test_model_family_of_an_ollama_tag_comes_from_the_start_of_the_tag(
    model_id: str, expected_family: str
) -> None:
    assert model_family(model_id) == expected_family


@pytest.mark.parametrize(
    ("ollama_model_id", "hosted_model_id"),
    [
        ("ollama:gemma4:26b", "gemini:gemma-4-31b-it"),
        ("ollama:gemma4:26b", "openrouter:google/gemma-4-26b-a4b-it"),
        ("ollama:gpt-oss:20b", "openrouter:openai/gpt-oss-120b"),
        ("ollama:qwen3.8:27b-thinking", "openrouter:qwen/qwen3.8-flash"),
    ],
)
def test_ollama_model_and_its_hosted_sibling_are_the_same_family(
    ollama_model_id: str, hosted_model_id: str
) -> None:
    assert model_family(ollama_model_id) == model_family(hosted_model_id)


def test_model_family_of_an_unknown_ollama_tag_is_an_error() -> None:
    with pytest.raises(ValueError, match="no family known for the Ollama tag"):
        model_family("ollama:unknown-model:7b")


@pytest.mark.parametrize("tag", Settings.model_fields["supported_models"].default["ollama"])
def test_every_ollama_tag_in_the_catalogue_has_a_model_family(tag: str) -> None:
    assert model_family(f"ollama:{tag}")


# ---------------------------------------------------------------- confidence intervals of the rates

JUDGE = "openrouter:deepseek/deepseek-v4-pro-0813"
INTERVALS = r"\(Wilson \d+–\d+ · boot \d+–\d+ · jack \d+–\d+\)"


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    labels_dir = tmp_path / "labels"
    labels_dir.mkdir()
    monkeypatch.setattr(files, "LABELS_DIR", labels_dir)
    directory = tmp_path / "data"
    directory.mkdir()
    return directory


def _fact_level(verdicts: list[bool]) -> FactLevelResult:
    return FactLevelResult(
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
                    sentence_index=index, faithful=faithful, error_type=None, reason="r"
                )
                for index, faithful in enumerate(verdicts)
            ]
        ),
        alignment=AlignmentJudgement(keyfacts=[]),
        judge_model=JUDGE,
        prompt_version="v1+v1",
        usage=UsageMetadata(),
    )


def _judged(item_id: str, origin: str, verdicts: list[bool]) -> JudgedItem:
    return JudgedItem(
        item_id=item_id,
        split="dev",
        origin=origin,
        fact_level=_fact_level(verdicts),
        coherence=CoherenceResult(
            judgement=CoherenceJudgement(coherent=True, reason="r"),
            judge_model=JUDGE,
            prompt_version="v1",
            usage=UsageMetadata(),
        ),
        error=None,
    )


def _no_keyfact_source(source_id: str) -> CalibrationSource:
    return CalibrationSource(
        source_id=source_id,
        set_name="cnn_dailymail",
        language="en",
        entry_id=source_id,
        input_text="Alpha rose.",
        keyfacts=[],
        keyfacts_approved=True,
        split="dev",
    )


def _summary_of(source_id: str, origin: str, sentence_count: int) -> CalibrationSummary:
    return CalibrationSummary(
        summary_id=f"{source_id}-{origin}",
        source_id=source_id,
        origin=origin,
        generator_model=None if origin == "golden" else "openrouter:qwen/qwen3.8-flash",
        processing_strategy=None if origin == "golden" else "direct",
        text="Alpha rose.",
        sentences=[f"Sentence {index}." for index in range(sentence_count)],
    )


def _faithfulness_labels(faithful: list[bool]) -> SummaryLabels:
    return SummaryLabels(
        sentences=[SentenceLabel(faithful=value, carries_keyfact=None) for value in faithful],
        keyfacts_present=[],
        coherent=True,
    )


def _write_dev_split(
    data_dir: Path,
    source_ids: list[str],
    labelled_summaries: dict[str, tuple[list[bool], list[bool]]] | None = None,
    negatives: list[tuple[str, str, bool]] | None = None,
    pairs: dict[str, bool] | None = None,
) -> None:
    """Every source gets a golden and an AI summary.

    labelled_summaries: source id -> (author's faithful labels, judge's faithful verdicts) of its AI summary.
    negatives: (negative id, source id, judge says faithful) of one-sentence negatives the author knows are unfaithful.
    pairs: source id -> whether the judge prefers the AI summary; the author always prefers the AI one.
    """
    labelled_summaries = labelled_summaries or {}
    sentence_counts = {
        source_id: len(labelled_summaries.get(source_id, ([], []))[0]) for source_id in source_ids
    }
    files.write_sample(
        data_dir,
        CalibrationSample(
            sources=[_no_keyfact_source(source_id) for source_id in source_ids],
            summaries=[
                _summary_of(source_id, origin, sentence_counts[source_id] or 1)
                for source_id in source_ids
                for origin in ("golden", "ai")
            ],
        ),
    )
    files.write_labels(
        CalibrationLabels(
            summaries={
                f"{source_id}-ai": _faithfulness_labels(author)
                for source_id, (author, _judge) in labelled_summaries.items()
            },
            pairs={
                source_id: PairVerdict(better_summary_id=f"{source_id}-ai")
                for source_id in (pairs or {})
            },
        )
    )
    items = {
        f"{source_id}-ai": _judged(f"{source_id}-ai", "ai", judge)
        for source_id, (_author, judge) in labelled_summaries.items()
    }
    for negative_id, _source_id, judge_says_faithful in negatives or []:
        items[negative_id] = _judged(negative_id, "negative", [judge_says_faithful])
    files.write_predictions(
        files.predictions_path(data_dir, JUDGE, "v1"),
        CandidatePredictions(
            judge_model=JUDGE,
            prompt_version="v1",
            items=items,
            pairs={
                source_id: PairPrediction(
                    source_id=source_id,
                    preferred="ai" if prefers_ai else "golden",
                    score=0.8 if prefers_ai else 0.2,
                    consistent=True,
                )
                for source_id, prefers_ai in (pairs or {}).items()
            },
        ),
    )
    if negatives:
        files.write_negatives(
            data_dir,
            [
                Negative(
                    negative_id=negative_id,
                    base_summary_id=f"{source_id}-golden",
                    kind="false_fact",
                    degree="one_sentence",
                    generator_model="openrouter:anthropic/claude-sonnet",
                    sentences=["Alpha fell."],
                    expected=NegativeExpectation(
                        sentence_faithful=[False],
                        sentence_carries_keyfact=[None],
                        keyfact_present=[],
                        coherent=None,
                        has_repetition=None,
                    ),
                )
                for negative_id, source_id, _judge_says_faithful in negatives
            ],
        )


def _rate_cells(data_dir: Path, metric: str, subset: str) -> tuple[str, str]:
    """The TPR and TNR cells of one row of the written report."""
    report = write_report(data_dir, "dev").read_text("utf-8")
    for line in report.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if cells[:2] == [metric, subset]:
            return cells[2], cells[3]
    raise AssertionError(f"no row {metric} / {subset} in the report:\n{report}")


def test_report_gives_each_rate_a_wilson_bootstrap_and_jackknife_interval(data_dir: Path) -> None:
    # 6 sources, 5 sentences each: four the author marked good and one bad.
    # The judge wrongly rejects a good sentence in sources 0 and 1 and misses the bad one in source 2.
    author = [True, True, True, True, False]
    judge_by_source = {
        "s0": [False, True, True, True, False],
        "s1": [True, False, True, True, False],
        "s2": [True, True, True, True, True],
        "s3": [True, True, True, True, False],
        "s4": [True, True, True, True, False],
        "s5": [True, True, True, True, False],
    }
    _write_dev_split(
        data_dir,
        list(judge_by_source),
        labelled_summaries={
            source_id: (author, judge) for source_id, judge in judge_by_source.items()
        },
    )

    true_positive_cell, true_negative_cell = _rate_cells(data_dir, "faithfulness", "all")

    # Wilson 22/24 is 74.2-97.7 %, 5/6 is 43.7-97.0 %
    assert re.fullmatch(r"92% \(Wilson 74–98 · boot \d+–\d+ · jack \d+–\d+\)", true_positive_cell)
    assert re.fullmatch(r"83% \(Wilson 44–97 · boot \d+–\d+ · jack \d+–\d+\)", true_negative_cell)


def test_report_with_one_source_has_no_bootstrap_or_jackknife_interval(data_dir: Path) -> None:
    _write_dev_split(
        data_dir,
        ["only"],
        labelled_summaries={"only": ([True, True, True, True], [True, True, True, True])},
    )

    true_positive_cell, true_negative_cell = _rate_cells(data_dir, "faithfulness", "all")

    assert true_positive_cell == "100% (Wilson 51–100 · boot — · jack —)"
    assert true_negative_cell == "—"


def test_bootstrap_resamples_the_sources_of_labelled_summaries_not_their_atoms(
    data_dir: Path,
) -> None:
    # Ten good sentences per source; the judge is right on every one in s0 and s1 and wrong on every one in s2.
    # Resampling atoms would keep the rate near 67 %; resampling sources can draw s2 three times, giving 0 %.
    author = [True] * 10
    judge_by_source = {"s0": [True] * 10, "s1": [True] * 10, "s2": [False] * 10}
    _write_dev_split(
        data_dir,
        list(judge_by_source),
        labelled_summaries={
            source_id: (author, judge) for source_id, judge in judge_by_source.items()
        },
    )

    true_positive_cell, _true_negative_cell = _rate_cells(data_dir, "faithfulness", "all")

    assert true_positive_cell.startswith("67% (Wilson 49–81 · boot 0–100 · jack ")


def test_bootstrap_resamples_a_negative_with_the_source_of_its_base_summary(data_dir: Path) -> None:
    # Ten negatives per source; the judge catches all of them in s0 and s1 and none in s2.
    sources = ["s0", "s1", "s2"]
    negatives = [
        (f"neg-{source_id}-{number}", source_id, source_id == "s2")
        for source_id in sources
        for number in range(10)
    ]
    _write_dev_split(data_dir, sources, negatives=negatives)

    true_positive_cell, true_negative_cell = _rate_cells(data_dir, "faithfulness", "negative")

    assert true_positive_cell == "—"
    assert true_negative_cell.startswith("67% (Wilson 49–81 · boot 0–100 · jack ")


def test_report_resamples_a_pair_atom_with_its_source(data_dir: Path) -> None:
    _write_dev_split(data_dir, ["s0", "s1", "s2"], pairs={"s0": True, "s1": True, "s2": False})

    true_positive_cell, true_negative_cell = _rate_cells(data_dir, "pair: prefers AI", "all")

    assert re.fullmatch(rf"67% {INTERVALS}", true_positive_cell)
    assert true_negative_cell == "—"

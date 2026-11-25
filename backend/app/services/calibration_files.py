"""Where the calibration files live and how they are read and written; the one place that knows the layout."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, TypeAdapter

from ..schemas.calibration_api import (
    CalibrationLabels,
    CalibrationSample,
    CalibrationSplit,
    DisagreementSample,
)
from ..schemas.judges import CoherenceResult, FactLevelResult

REPO_ROOT = Path(__file__).resolve().parents[3]
# Committed: ids and verdicts only, no source text.
LABELS_DIR = REPO_ROOT / "eval" / "calibration" / "labels"

_SAMPLE_FILE = "sample.json"
_NEGATIVES_FILE = "negatives.json"
_NEGATIVE_CANDIDATES_FILE = "negative_candidates.json"
_REVIEW_DIR = "review"
_PREDICTIONS_DIR = "predictions"
_LABELS_FILE = "labels.json"
_DISAGREEMENTS_FILE = "disagreements.json"


class NegativeExpectation(BaseModel):
    """What a perfect judge answers on the negative; None where the perturbation leaves it undetermined."""

    sentence_faithful: list[bool | None]
    sentence_carries_keyfact: list[bool | None]
    keyfact_present: list[bool | None]
    coherent: bool | None
    has_repetition: bool | None


class Negative(BaseModel):
    negative_id: str
    base_summary_id: str
    kind: str
    degree: str
    generator_model: str
    sentences: list[str]
    expected: NegativeExpectation


_NEGATIVES = TypeAdapter(list[Negative])


def _write_atomically(path: Path, content: str) -> None:
    """Hours of labelling live in these files; a crash mid-write must leave the old version."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(path.suffix + ".partial")
    partial.write_text(content, encoding="utf-8")
    os.replace(partial, path)


def read_sample(data_dir: Path) -> CalibrationSample:
    return CalibrationSample.model_validate_json((data_dir / _SAMPLE_FILE).read_text("utf-8"))


def write_sample(data_dir: Path, sample: CalibrationSample) -> None:
    _write_atomically(data_dir / _SAMPLE_FILE, sample.model_dump_json(indent=2))


def read_labels() -> CalibrationLabels:
    path = LABELS_DIR / _LABELS_FILE
    if not path.exists():
        return CalibrationLabels()  # nothing labelled yet
    return CalibrationLabels.model_validate_json(path.read_text("utf-8"))


def write_labels(labels: CalibrationLabels) -> None:
    _write_atomically(LABELS_DIR / _LABELS_FILE, labels.model_dump_json(indent=2))


def read_disagreements(data_dir: Path) -> DisagreementSample:
    return DisagreementSample.model_validate_json(
        (data_dir / _DISAGREEMENTS_FILE).read_text("utf-8")
    )


def write_disagreements(data_dir: Path, sample: DisagreementSample) -> Path:
    """Written once: the author's labels refer to its item ids, so a new sample would orphan them."""
    path = data_dir / _DISAGREEMENTS_FILE
    if path.exists():
        raise FileExistsError(f"{path} exists; labels may refer to it, move it away first")
    _write_atomically(path, sample.model_dump_json(indent=2))
    return path


def negatives_collected(data_dir: Path) -> bool:
    return (data_dir / _NEGATIVES_FILE).exists()


def read_negatives(data_dir: Path) -> list[Negative]:
    return _NEGATIVES.validate_json((data_dir / _NEGATIVES_FILE).read_text("utf-8"))


def write_negatives(data_dir: Path, negatives: list[Negative]) -> None:
    _write_atomically(
        data_dir / _NEGATIVES_FILE, _NEGATIVES.dump_json(negatives, indent=2).decode()
    )


def review_dir(data_dir: Path) -> Path:
    """Nested git repository: originals committed, negatives in the working tree for `git add -p`."""
    return data_dir / _REVIEW_DIR


def negative_candidates_path(data_dir: Path) -> Path:
    return data_dir / _NEGATIVE_CANDIDATES_FILE


def read_negative_candidates(data_dir: Path) -> list[Negative]:
    return _NEGATIVES.validate_json(negative_candidates_path(data_dir).read_text("utf-8"))


def write_negative_candidates(data_dir: Path, negatives: list[Negative]) -> None:
    _write_atomically(
        negative_candidates_path(data_dir), _NEGATIVES.dump_json(negatives, indent=2).decode()
    )


class JudgedItem(BaseModel):
    """One summary or negative as one candidate judged it; error holds why the judge's answer was unusable."""

    item_id: str
    split: CalibrationSplit
    origin: Literal["golden", "ai", "negative"]
    fact_level: FactLevelResult | None
    coherence: CoherenceResult | None
    error: str | None


class PairPrediction(BaseModel):
    source_id: str
    preferred: Literal["ai", "golden", "tie"]
    score: float  # above 0.5 favours the AI summary, averaged over both presentation orders
    consistent: bool


class SummarizationReference(BaseModel):
    summary_id: str
    score: float
    passed: bool


class CandidatePredictions(BaseModel):
    judge_model: str
    prompt_version: str
    items: dict[str, JudgedItem] = Field(default_factory=dict)
    pairs: dict[str, PairPrediction] = Field(default_factory=dict)
    summarization_metric: dict[str, SummarizationReference] = Field(default_factory=dict)


def predictions_path(data_dir: Path, judge_model: str, prompt_version: str) -> Path:
    file_name = f"{judge_model.replace('/', '_').replace(':', '__')}__{prompt_version}.json"
    return data_dir / _PREDICTIONS_DIR / file_name


def all_predictions(data_dir: Path) -> list[CandidatePredictions]:
    return [
        CandidatePredictions.model_validate_json(path.read_text("utf-8"))
        for path in sorted((data_dir / _PREDICTIONS_DIR).glob("*.json"))
    ]


def read_predictions(path: Path, judge_model: str, prompt_version: str) -> CandidatePredictions:
    if not path.exists():
        return CandidatePredictions(judge_model=judge_model, prompt_version=prompt_version)
    return CandidatePredictions.model_validate_json(path.read_text("utf-8"))


def write_predictions(path: Path, predictions: CandidatePredictions) -> None:
    _write_atomically(path, predictions.model_dump_json(indent=2))

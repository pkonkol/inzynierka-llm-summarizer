"""E3: do key facts from another extractor give the same completeness difference between two models?

Completeness of already judged summaries is recomputed on key facts from `--keyfact-model`, aligned by `--judge`
on the sentence split stored with that judge's judgement. The baseline is the same judge's stored completeness on the
set's stored key facts. Nothing is written to the database; model answers are cached in a file, so an interrupted run
resumes where it stopped.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from statistics import fmean
from typing import Any

import httpx
import structlog

from app.core.config import settings
from app.schemas.evaluation_run_api import EvaluationRunEntryResponse
from app.schemas.judges import AlignmentJudgement
from app.services.llm import LlmOutputError
from app.services.metrics.fact_level_judges import JudgeModelRef, align_keyfacts, extract_keyfacts
from calibration.agreement_stats import cluster_bootstrap_interval
from calibration.compare_judges import RunWithEntries, fetch_runs, run_model
from calibration.run_grid import authenticated_client, fetch_set_export

log = structlog.get_logger()

REPORT_MARKDOWN = "keyfact_comparison.md"
REPORT_CSV = "keyfact_comparison.csv"
CACHE_FILE = "keyfact_comparison_cache.jsonl"
GPT_OSS = "ollama:gpt-oss:20b"
DEFAULT_PAIR = ("ollama:qwen3.8:27b", "ollama:qwen3.5:4b")
AGREEMENT_TOLERANCE = (
    0.03  # decided by the author on 2026-12-21: the narrowest band 100 sources can show
)

EntryKey = tuple[str, str]  # (evaluation set name, url): one source, shared by every run of the set


@dataclass(frozen=True)
class Source:
    key: EntryKey
    language: str
    input_text: str
    stored_keyfacts_model: str


@dataclass(frozen=True)
class EntryCompleteness:
    key: EntryKey
    model: str
    stored: float  # the judge's completeness on the set's stored key facts
    new: float  # the same judge's completeness on key facts from the other extractor


@dataclass(frozen=True)
class Alignments:
    completeness: list[EntryCompleteness]
    skipped: Counter[str] = field(default_factory=Counter)  # reason -> summaries left out


@dataclass(frozen=True)
class ComparisonRow:
    keyfacts: str  # "stored (<model>)", "new (<model>)" or "new - stored"
    pair: str
    difference: float
    ci_low: float | None
    ci_high: float | None
    n: int
    verdict: str  # filled on the "new - stored" row only


class AnswerCache:
    """Key facts and alignments already paid for, one JSON line each, appended as they arrive."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.answers: dict[str, dict[str, Any]] = {}
        if path.exists():
            for line in path.read_text("utf-8").splitlines():
                record = json.loads(line)
                self.answers[record["key"]] = record["value"]
        self.hits = 0

    def get(self, key: str) -> dict[str, Any] | None:
        if key in self.answers:
            self.hits += 1
        return self.answers.get(key)

    def put(self, key: str, value: dict[str, Any]) -> None:
        self.answers[key] = value
        with self.path.open("a", encoding="utf-8") as cache_file:
            cache_file.write(json.dumps({"key": key, "value": value}, ensure_ascii=False) + "\n")


# --- inputs ---------------------------------------------------------------------------------------


def fetch_sources(client: httpx.Client, runs: list[RunWithEntries]) -> dict[EntryKey, Source]:
    """Source text of every entry with stored key facts in the runs' sets, with the model that extracted them."""
    stored_keyfacts_model = {
        (run.run.evaluation_set_name, entry.url): entry.keyfacts.model
        for run in runs
        for entry in run.entries
        if entry.keyfacts is not None
    }
    sources: dict[EntryKey, Source] = {}
    set_ids = {run.run.evaluation_set_id for run in runs}
    for set_id in sorted(set_ids):
        export = fetch_set_export(client, set_id)
        for entry in export.entries:
            key = (export.name, entry.url)
            if key in stored_keyfacts_model:
                sources[key] = Source(
                    key, export.language, entry.input_text, stored_keyfacts_model[key]
                )
    return sources


# --- model calls ----------------------------------------------------------------------------------


async def extract_new_keyfacts(
    sources: dict[EntryKey, Source], keyfact_model: JudgeModelRef, cache: AnswerCache
) -> dict[EntryKey, list[str]]:
    """Key facts of every source from keyfact_model; a source whose extraction is unusable is left out."""
    keyfacts: dict[EntryKey, list[str]] = {}
    for position, source in enumerate(sources.values(), start=1):
        cache_key = json.dumps(["keyfacts", keyfact_model.model_id(), *source.key])
        cached = cache.get(cache_key)
        if cached is None:
            log.info("extracting key facts", source=position, of=len(sources), url=source.key[1])
            try:
                cached = {
                    "keyfacts": await extract_keyfacts(
                        source.input_text, source.language, keyfact_model
                    )
                }
            except LlmOutputError as error:
                cached = {"error": str(error)}
            cache.put(cache_key, cached)
        if "keyfacts" in cached:
            keyfacts[source.key] = cached["keyfacts"]
    return keyfacts


async def align_summaries(
    runs: list[RunWithEntries],
    new_keyfacts: dict[EntryKey, list[str]],
    judge: JudgeModelRef,
    keyfact_model: JudgeModelRef,
    cache: AnswerCache,
) -> Alignments:
    """Completeness on the stored and on the new key facts, for every summary the judge scored usably on both."""
    alignments = Alignments(completeness=[])
    for run in runs:
        for entry in run.entries:
            key = (run.run.evaluation_set_name, entry.url)
            stored = _stored_judgement(entry, judge)
            if stored is None:
                alignments.skipped["summaries without a stored judgement"] += 1
                continue
            if key not in new_keyfacts:
                alignments.skipped["summaries whose source got no new key facts"] += 1
                continue
            stored_completeness, sentences = stored
            cache_key = json.dumps(
                [
                    "alignment",
                    judge.model_id(),
                    keyfact_model.model_id(),
                    run.run.id,
                    entry.entry_id,
                ]
            )
            cached = cache.get(cache_key)
            if cached is None:
                log.info("aligning key facts", run_id=run.run.id, entry_id=entry.entry_id)
                cached = await _new_completeness(new_keyfacts[key], sentences, judge)
                cache.put(cache_key, cached)
            if "completeness" not in cached:
                alignments.skipped["summaries with an unusable alignment"] += 1
                continue
            alignments.completeness.append(
                EntryCompleteness(
                    key, run_model(run.run), stored_completeness, cached["completeness"]
                )
            )
    return alignments


def _stored_judgement(
    entry: EvaluationRunEntryResponse, judge: JudgeModelRef
) -> tuple[float, list[str]] | None:
    """The judge's stored completeness and sentence split; None when the judge has no usable judgement."""
    if entry.ai_metrics is None:
        return None
    for judgement in entry.ai_metrics.judges:
        if judgement.judge_model == judge.model_id() and judgement.fact_level is not None:
            return judgement.fact_level.scores.completeness, judgement.sentences
    return None


async def _new_completeness(
    keyfacts: list[str], sentences: list[str], judge: JudgeModelRef
) -> dict[str, Any]:
    try:
        alignment, _usage = await align_keyfacts(keyfacts, sentences, judge)
        return {"completeness": alignment_completeness(alignment, len(sentences))}
    except (LlmOutputError, ValueError) as error:
        return {"error": str(error)}


def alignment_completeness(alignment: AlignmentJudgement, sentence_count: int) -> float:
    """Share of key facts present; ValueError on the inconsistencies the stored judgements reject too."""
    for match in alignment.keyfacts:
        if match.present != bool(match.sentence_indices):
            raise ValueError(
                f"key fact {match.keyfact_index}: present={match.present} with sentences {match.sentence_indices}"
            )
        if any(not 0 <= index < sentence_count for index in match.sentence_indices):
            raise ValueError(
                f"key fact {match.keyfact_index} aligned to missing sentences {match.sentence_indices}"
            )
    return sum(match.present for match in alignment.keyfacts) / len(alignment.keyfacts)


# --- statistics -----------------------------------------------------------------------------------


def paired_differences(
    completeness: list[EntryCompleteness],
    pair: tuple[str, str],
    stored_model: str,
    new_model: str,
) -> list[ComparisonRow]:
    """first - second on stored key facts, on new key facts, and the change between the two, over sources both models have."""
    first, second = pair
    by_model = {
        model: {item.key: item for item in completeness if item.model == model} for model in pair
    }
    keys = sorted(by_model[first].keys() & by_model[second].keys())
    stored_differences = [
        by_model[first][key].stored - by_model[second][key].stored for key in keys
    ]
    new_differences = [by_model[first][key].new - by_model[second][key].new for key in keys]
    change = [new - stored for new, stored in zip(new_differences, stored_differences, strict=True)]
    pair_label = f"{first} - {second}"

    stored_row = _row(f"stored ({stored_model})", pair_label, stored_differences)
    new_row = _row(f"new ({new_model})", pair_label, new_differences)
    change_row = _row("new - stored", pair_label, change)
    verdict = agreement_verdict(change_row, stored_row, new_row)
    return [stored_row, new_row, replace(change_row, verdict=verdict)]


def _row(keyfacts: str, pair: str, differences: Sequence[float]) -> ComparisonRow:
    interval = cluster_bootstrap_interval(differences, fmean)
    return ComparisonRow(
        keyfacts=keyfacts,
        pair=pair,
        difference=fmean(differences) if differences else float("nan"),
        ci_low=None if interval is None else interval[0],
        ci_high=None if interval is None else interval[1],
        n=len(differences),
        verdict="",
    )


def agreement_verdict(change: ComparisonRow, stored: ComparisonRow, new: ComparisonRow) -> str:
    """Agree when the 95 % interval of the change lies within ±AGREEMENT_TOLERANCE and the difference keeps its sign."""
    if change.ci_low is None or change.ci_high is None:
        return "undecided: too few sources"
    within_tolerance = (
        -AGREEMENT_TOLERANCE <= change.ci_low and change.ci_high <= AGREEMENT_TOLERANCE
    )
    same_sign = (stored.difference > 0) == (new.difference > 0)
    if within_tolerance and same_sign:
        return "agree"
    reasons = []
    if not within_tolerance:
        reasons.append(f"interval outside ±{AGREEMENT_TOLERANCE:.2f}")
    if not same_sign:
        reasons.append("sign differs")
    return "disagree: " + ", ".join(reasons)


# --- report ---------------------------------------------------------------------------------------


def write_report(
    data_dir: Path, rows: list[ComparisonRow], skipped: Counter[str], cache_hits: int
) -> list[Path]:
    markdown_path = data_dir / REPORT_MARKDOWN
    csv_path = data_dir / REPORT_CSV
    markdown_path.write_text("\n".join(_report_markdown(rows, skipped, cache_hits)), "utf-8")
    with csv_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(
            csv_file, fieldnames=[field.name for field in fields(ComparisonRow)]
        )
        writer.writeheader()
        writer.writerows(asdict(row) for row in rows)
    return [markdown_path, csv_path]


def _report_markdown(
    rows: list[ComparisonRow], skipped: Counter[str], cache_hits: int
) -> list[str]:
    lines = [
        "# Key facts from another extractor: completeness difference between two models",
        "",
        f"Completeness difference (first - second) with a 95 % bootstrap interval over sources. Agreement: the interval of "
        f"new - stored within ±{AGREEMENT_TOLERANCE:.2f} and the same sign on both key fact sets.",
        "",
        "| key facts | pair | difference | 95 % CI | n | verdict |",
        "|---|---|---|---|---|---|",
    ]
    for row in rows:
        interval = (
            ""
            if row.ci_low is None or row.ci_high is None
            else f"[{row.ci_low:+.3f}; {row.ci_high:+.3f}]"
        )
        lines.append(
            f"| {row.keyfacts} | {row.pair} | {row.difference:+.3f} | {interval} | {row.n} | {row.verdict} |"
        )
    lines += [
        "",
        "Left out: "
        + (", ".join(f"{count} {reason}" for reason, count in skipped.items()) or "nothing")
        + ".",
        f"Answers taken from the cache: {cache_hits}.",
    ]
    return lines


# --- main -----------------------------------------------------------------------------------------


async def compare(
    client: httpx.Client,
    data_dir: Path,
    run_ids: list[str],
    judge: JudgeModelRef,
    keyfact_model: JudgeModelRef,
    pair: tuple[str, str],
) -> list[Path]:
    cache = AnswerCache(data_dir / CACHE_FILE)
    runs = fetch_runs(client, run_ids)
    require_one_run_per_model_and_set(runs)
    sources = fetch_sources(client, runs)
    new_keyfacts = await extract_new_keyfacts(sources, keyfact_model, cache)
    alignments = await align_summaries(runs, new_keyfacts, judge, keyfact_model, cache)
    stored_model = _single_stored_model(sources)
    rows = paired_differences(alignments.completeness, pair, stored_model, keyfact_model.model_id())
    skipped = Counter({"sources with unusable new key facts": len(sources) - len(new_keyfacts)})
    skipped.update(alignments.skipped)
    log.info("cache", hits=cache.hits)
    return write_report(data_dir, rows, skipped, cache.hits)


def require_one_run_per_model_and_set(runs: list[RunWithEntries]) -> None:
    """Two runs of one model on one set (e.g. two strategies) would overwrite each other's sources in the pairing."""
    runs_by_cell: dict[tuple[str, str], list[str]] = {}
    for run in runs:
        cell = (run_model(run.run), run.run.evaluation_set_name)
        runs_by_cell.setdefault(cell, []).append(run.run.id)
    repeated = {cell: run_ids for cell, run_ids in runs_by_cell.items() if len(run_ids) > 1}
    if repeated:
        raise ValueError(f"more than one run per model and set: {repeated}")


def _single_stored_model(sources: dict[EntryKey, Source]) -> str:
    models = {source.stored_keyfacts_model for source in sources.values()}
    if len(models) != 1:
        raise ValueError(f"stored key facts come from {sorted(models)}, expected one model")
    return models.pop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runs", nargs="+", required=True, help="evaluation run ids of both models"
    )
    parser.add_argument(
        "--judge",
        default=GPT_OSS,
        metavar="PROVIDER:MODEL",
        help=f"aligns the key facts; default {GPT_OSS}",
    )
    parser.add_argument(
        "--keyfact-model",
        default=GPT_OSS,
        metavar="PROVIDER:MODEL",
        help=f"extracts the new key facts; default {GPT_OSS}",
    )
    parser.add_argument(
        "--pair",
        nargs=2,
        default=list(DEFAULT_PAIR),
        metavar=("FIRST", "SECOND"),
        help=f"generators compared as FIRST - SECOND; default {' '.join(DEFAULT_PAIR)}",
    )
    parser.add_argument("--api-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()

    if settings.calibration_data_dir is None:
        raise SystemExit("set CALIBRATION_DATA_DIR")
    client = authenticated_client(args.api_url, settings.auth_secret.get_secret_value())
    written = asyncio.run(
        compare(
            client,
            settings.calibration_data_dir,
            args.runs,
            JudgeModelRef.parse(args.judge),
            JudgeModelRef.parse(args.keyfact_model),
            tuple(args.pair),
        )
    )
    for path in written:
        print(path)


if __name__ == "__main__":
    main()

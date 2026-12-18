"""E3 results: summary quality per generator and per evaluation set, with n and 95% intervals, from one judge."""

from __future__ import annotations

import argparse
import csv
import itertools
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from statistics import fmean
from typing import Any, NamedTuple

import httpx
import structlog

from app.core.config import settings
from app.schemas.evaluation_run_api import EvaluationRunEntryResponse
from app.schemas.evaluation_set_api import EvaluationSetExportResponse
from app.schemas.judges import SummaryJudgement
from app.services.metrics.fact_level_judges import MAIN_JUDGE
from calibration.agreement_stats import cluster_bootstrap_interval
from calibration.build_e3_subsets import reference_outgrows_input
from calibration.compare_judges import RunWithEntries, fetch_runs, run_model
from calibration.opus_sets import OPUS_SET_PREFIX, human_set_of, opus_spec_of
from calibration.run_grid import authenticated_client, fetch_set_export

log = structlog.get_logger()

JUDGE_METRICS = ("faithfulness", "completeness", "conciseness", "coherence")
REFERENCE_METRICS = ("rouge1", "rouge2", "rougeL", "meteor")
PAIRED_METRICS = (*JUDGE_METRICS, *REFERENCE_METRICS)
METRICS = (*PAIRED_METRICS, "words")
GOLDEN_LABEL_PREFIX = "golden ("
HUMAN_GOLDEN = "golden (human)"
OPUS_GOLDEN = "golden (Opus)"
E3_SPEC = "e3"
ALL_SETS = "all"
FULL_SOURCES_SUFFIX = " (full sources)"
ALL_SETS_FULL_SOURCES = ALL_SETS + FULL_SOURCES_SUFFIX
RESULTS_MARKDOWN = "e3_results.md"
RESULTS_CSV = "e3_results.csv"
PAIRED_MARKDOWN = "e3_paired.md"
PAIRED_CSV = "e3_paired.csv"

type EntryKey = tuple[str, str]  # (report set name, entry url): one input text
type GroupKey = tuple[str, str, str]  # (report set name, summary source, metric)


@dataclass(frozen=True)
class ResultRow:
    set_name: str
    summary_source: str
    metric: str
    mean: float
    n: int
    ci_low: float | None
    ci_high: float | None


@dataclass(frozen=True)
class PairedRow:
    set_name: str
    first_source: str
    second_source: str
    metric: str
    mean_difference: float  # first - second
    n: int
    ci_low: float | None
    ci_high: float | None


@dataclass(frozen=True)
class _JudgedSummary:
    report_set: str
    summary_source: str  # the run's provider:model, or a golden label
    url: str
    values: dict[str, float]  # metric -> value; a metric without a usable value is absent


def result_rows(
    runs: list[RunWithEntries],
    judge_model: str,
    fragment_inputs: frozenset[EntryKey] = frozenset(),
) -> list[ResultRow]:
    """One row per set x summary source x metric; with fragment inputs also the same rows without them."""
    values: dict[GroupKey, list[float]] = defaultdict(list)
    for summary in _judged_summaries(runs, judge_model):
        for set_name in _report_sets(summary, fragment_inputs):
            for metric, value in summary.values.items():
                values[(set_name, summary.summary_source, metric)].append(value)
    return [
        ResultRow(
            set_name=set_name,
            summary_source=summary_source,
            metric=metric,
            **_estimate(group_values)._asdict(),
        )
        for (set_name, summary_source, metric), group_values in sorted(values.items())
    ]


def paired_rows(
    runs: list[RunWithEntries],
    judge_model: str,
    fragment_inputs: frozenset[EntryKey] = frozenset(),
) -> list[PairedRow]:
    """Mean difference of every pair of summary sources over the entries both have, in the pooled sets only: all, and all (full sources)."""
    values_by_entry = _values_by_entry(runs, judge_model, fragment_inputs)
    set_names = sorted({set_name for set_name, _, _ in values_by_entry})
    sources = _in_pair_order({source for _, source, _ in values_by_entry})
    rows: list[PairedRow] = []
    for set_name, (first, second), metric in itertools.product(
        set_names, itertools.combinations(sources, 2), PAIRED_METRICS
    ):
        first_values = values_by_entry.get((set_name, first, metric), {})
        second_values = values_by_entry.get((set_name, second, metric), {})
        shared = sorted(first_values.keys() & second_values.keys())
        if shared:
            differences = [first_values[key] - second_values[key] for key in shared]
            estimate = _estimate(differences)
            paired_row = PairedRow(
                set_name=set_name,
                first_source=first,
                second_source=second,
                metric=metric,
                mean_difference=estimate.mean,
                n=estimate.n,
                ci_low=estimate.ci_low,
                ci_high=estimate.ci_high,
            )
            rows.append(paired_row)
    return rows


def _in_pair_order(sources: set[str]) -> list[str]:
    """Models before goldens, models in reverse alphabetical order, goldens alphabetically: in E3 a pair reads larger or newer model - smaller, model - golden, Opus - human."""
    goldens = sorted(source for source in sources if source.startswith(GOLDEN_LABEL_PREFIX))
    models = sorted((source for source in sources if source not in goldens), reverse=True)
    return [*models, *goldens]


def write_results(data_dir: Path, results: list[ResultRow], paired: list[PairedRow]) -> list[Path]:
    markdown_path = data_dir / RESULTS_MARKDOWN
    paired_markdown_path = data_dir / PAIRED_MARKDOWN
    markdown_path.write_text("\n".join(_results_markdown(results)), "utf-8")
    paired_markdown_path.write_text("\n".join(_paired_markdown(paired)), "utf-8")
    csv_path = _write_csv(data_dir / RESULTS_CSV, ResultRow, results)
    paired_csv_path = _write_csv(data_dir / PAIRED_CSV, PairedRow, paired)
    return [markdown_path, csv_path, paired_markdown_path, paired_csv_path]


def fragment_inputs_of(
    evaluation_sets: list[EvaluationSetExportResponse],
) -> frozenset[EntryKey]:
    """Entries whose human reference outgrows the input text: the input is a fragment of the summarised article."""
    return frozenset(
        (evaluation_set.name, entry.url)
        for evaluation_set in evaluation_sets
        for entry in evaluation_set.entries
        if entry.golden_summary is not None
        and reference_outgrows_input(entry.input_text, entry.golden_summary)
    )


# --- per-summary values --------------------------------------------------------------------------


def _judged_summaries(runs: list[RunWithEntries], judge_model: str) -> Iterator[_JudgedSummary]:
    """Every AI summary of a run on a human-reference set, and every reference once per set entry."""
    golden_seen: set[tuple[str, str]] = set()
    for run_with_entries in runs:
        set_name = run_with_entries.run.evaluation_set_name
        is_opus_set = set_name.startswith(OPUS_SET_PREFIX)
        report_set = human_set_of(set_name) if is_opus_set else set_name
        golden_label = _opus_golden_label(set_name) if is_opus_set else HUMAN_GOLDEN
        model = run_model(run_with_entries.run)
        for entry in run_with_entries.entries:
            if not is_opus_set and entry.ai_summary is not None:
                ai_values = _ai_values(entry, entry.ai_summary, judge_model)
                yield _JudgedSummary(report_set, model, entry.url, ai_values)
            is_new_golden = (set_name, entry.entry_id) not in golden_seen
            if is_new_golden and entry.golden_summary is not None:
                golden_seen.add((set_name, entry.entry_id))
                golden_values = {
                    **_judge_values(entry.golden_judges, judge_model),
                    "words": _word_count(entry.golden_summary),
                }
                yield _JudgedSummary(report_set, golden_label, entry.url, golden_values)


def _opus_golden_label(opus_set_name: str) -> str:
    """golden (Opus) for the e3 spec, which matches the human reference's length; golden (Opus, <spec>) for a preset."""
    spec_name = opus_spec_of(opus_set_name)
    return OPUS_GOLDEN if spec_name == E3_SPEC else f"{OPUS_GOLDEN.removesuffix(')')}, {spec_name})"


def _ai_values(
    entry: EvaluationRunEntryResponse, ai_summary: str, judge_model: str
) -> dict[str, float]:
    judgements = [] if entry.ai_metrics is None else entry.ai_metrics.judges
    values = _judge_values(judgements, judge_model)
    if entry.cross_metrics is not None:
        for metric in REFERENCE_METRICS:
            value = getattr(entry.cross_metrics, metric)
            if value is not None:
                values[metric] = value
    values["words"] = _word_count(ai_summary)
    return values


def _judge_values(judgements: list[SummaryJudgement], judge_model: str) -> dict[str, float]:
    """Empty for an unusable or missing verdict, which is left out of the judge metrics' n."""
    for judgement in judgements:
        if (
            judgement.judge_model == judge_model
            and judgement.error is None
            and judgement.fact_level is not None
            and judgement.coherence is not None
        ):
            scores = judgement.fact_level.scores
            return {
                "faithfulness": scores.faithfulness,
                "completeness": scores.completeness,
                "conciseness": scores.conciseness,
                "coherence": 1.0 if judgement.coherence.judgement.coherent else 0.0,
            }
    return {}


def _report_sets(summary: _JudgedSummary, fragment_inputs: frozenset[EntryKey]) -> list[str]:
    """Its own set and all, plus the full-sources views unless its input is a fragment.

    A set gets its full-sources view only when it has a fragment input; all gets one when any set does.
    """
    report_sets = [summary.report_set, ALL_SETS]
    if (summary.report_set, summary.url) in fragment_inputs:
        return report_sets
    set_has_fragments = any(set_name == summary.report_set for set_name, _ in fragment_inputs)
    if set_has_fragments:
        report_sets.append(summary.report_set + FULL_SOURCES_SUFFIX)
    if fragment_inputs:
        report_sets.append(ALL_SETS_FULL_SOURCES)
    return report_sets


def _values_by_entry(
    runs: list[RunWithEntries], judge_model: str, fragment_inputs: frozenset[EntryKey]
) -> dict[GroupKey, dict[EntryKey, float]]:
    """(pooled set, summary source, metric) -> value per entry; ValueError on two summaries of one source for one entry."""
    values_by_entry: dict[tuple[str, str, str], dict[EntryKey, float]] = defaultdict(dict)
    for summary in _judged_summaries(runs, judge_model):
        entry_key = (summary.report_set, summary.url)
        set_names = [
            set_name
            for set_name in _report_sets(summary, fragment_inputs)
            if set_name in (ALL_SETS, ALL_SETS_FULL_SOURCES)
        ]
        paired_values = {m: v for m, v in summary.values.items() if m in PAIRED_METRICS}
        for set_name, (metric, value) in itertools.product(set_names, paired_values.items()):
            entry_values = values_by_entry[(set_name, summary.summary_source, metric)]
            if entry_key in entry_values:
                raise ValueError(f"two summaries of {summary.summary_source} for {entry_key}")
            entry_values[entry_key] = value
    return values_by_entry


def _word_count(text: str) -> int:
    return len(text.split())


class _Estimate(NamedTuple):
    mean: float
    n: int
    ci_low: float | None
    ci_high: float | None


def _estimate(values: list[float]) -> _Estimate:
    """Mean, n and the 95% bootstrap interval (None below two values)."""
    interval = cluster_bootstrap_interval(values, fmean)
    if interval is None:
        return _Estimate(fmean(values), len(values), None, None)
    return _Estimate(fmean(values), len(values), interval[0], interval[1])


# --- files ---------------------------------------------------------------------------------------


def _write_csv(path: Path, row_type: type, rows: list[Any]) -> Path:
    with path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=[field.name for field in fields(row_type)])
        writer.writeheader()
        writer.writerows(asdict(row) for row in rows)
    return path


def _results_markdown(rows: list[ResultRow]) -> list[str]:
    set_names = sorted(
        {row.set_name for row in rows}, key=lambda name: (name.startswith(ALL_SETS), name)
    )
    lines = [
        "# E3 results",
        "",
        "Cell: mean [95% bootstrap interval over summaries] (n). Judge metrics are shares in 0–1; words is a count.",  # noqa: RUF001 - en dash is the range sign
        f"Sets ending in{FULL_SOURCES_SUFFIX} leave out entries whose human reference is longer than half the source.",
    ]
    for metric in METRICS:
        metric_rows = {
            (row.summary_source, row.set_name): row for row in rows if row.metric == metric
        }
        if not metric_rows:
            continue
        lines += ["", f"## {metric}", "", f"| summaries | {' | '.join(set_names)} |"]
        lines.append("|---|" + "---:|" * len(set_names))
        for label in sorted({summary_source for summary_source, _ in metric_rows}):
            cells = [_result_cell(metric_rows.get((label, set_name))) for set_name in set_names]
            lines.append(f"| {label} | {' | '.join(cells)} |")
    return [*lines, ""]


def _paired_markdown(rows: list[PairedRow]) -> list[str]:
    set_names = sorted({row.set_name for row in rows})
    lines = [
        "# E3 paired differences",
        "",
        "Cell: mean of (first - second) over the entries both sources have [95% bootstrap interval over entries] (n).",
        "Pair order: models before goldens, models in reverse alphabetical order of their labels, goldens alphabetically (golden (Opus) before golden (human)).",
        "An interval that leaves out 0 marks a difference the sample supports.",
    ]
    for metric in PAIRED_METRICS:
        metric_rows = {
            (row.first_source, row.second_source, row.set_name): row
            for row in rows
            if row.metric == metric
        }
        if not metric_rows:
            continue
        lines += ["", f"## {metric}", "", f"| first | second | {' | '.join(set_names)} |"]
        lines.append("|---|---|" + "---:|" * len(set_names))
        for first, second in sorted({(first, second) for first, second, _ in metric_rows}):
            cells = [_paired_cell(metric_rows.get((first, second, name))) for name in set_names]
            lines.append(f"| {first} | {second} | {' | '.join(cells)} |")
    return [*lines, ""]


def _result_cell(row: ResultRow | None) -> str:
    if row is None:
        return "—"
    return _interval_text(row.mean, row.n, row.ci_low, row.ci_high, _number)


def _paired_cell(row: PairedRow | None) -> str:
    if row is None:
        return "—"
    return _interval_text(row.mean_difference, row.n, row.ci_low, row.ci_high, _signed_number)


def _interval_text(
    estimate: float,
    n: int,
    ci_low: float | None,
    ci_high: float | None,
    number: Callable[[float], str],
) -> str:
    if ci_low is None or ci_high is None:
        return f"{number(estimate)} (n={n})"
    return f"{number(estimate)} [{number(ci_low)}–{number(ci_high)}] (n={n})"  # noqa: RUF001 - en dash is the range sign


def _number(value: float) -> str:
    return f"{value:.0f}" if abs(value) >= 10 else f"{value:.3f}"


def _signed_number(value: float) -> str:
    return f"{value:+.3f}"


# --- main ----------------------------------------------------------------------------------------


def _fetch_human_reference_sets(
    client: httpx.Client, runs: list[RunWithEntries]
) -> list[EvaluationSetExportResponse]:
    set_ids = sorted(
        {
            run_with_entries.run.evaluation_set_id
            for run_with_entries in runs
            if not run_with_entries.run.evaluation_set_name.startswith(OPUS_SET_PREFIX)
        }
    )
    return [fetch_set_export(client, set_id) for set_id in set_ids]


def main() -> None:
    """Fetch the given runs and write e3_results and e3_paired (md and csv) into CALIBRATION_DATA_DIR."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", nargs="+", required=True, help="evaluation run ids")
    parser.add_argument("--judge", default=MAIN_JUDGE.model_id(), metavar="PROVIDER:MODEL")
    parser.add_argument("--api-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()

    if settings.calibration_data_dir is None:
        raise SystemExit("set CALIBRATION_DATA_DIR")
    client = authenticated_client(args.api_url, settings.auth_secret.get_secret_value())
    runs = fetch_runs(client, args.runs)
    fragment_inputs = fragment_inputs_of(_fetch_human_reference_sets(client, runs))
    log.info("fragment inputs found", entries=len(fragment_inputs))
    paths = write_results(
        settings.calibration_data_dir,
        result_rows(runs, args.judge, fragment_inputs),
        paired_rows(runs, args.judge, fragment_inputs),
    )
    log.info("e3 results written", paths=[str(path) for path in paths])


if __name__ == "__main__":
    main()

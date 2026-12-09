"""E3 results: summary quality per generator and per evaluation set, with n and 95% intervals, from one judge."""

from __future__ import annotations

import argparse
import csv
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from statistics import fmean

import structlog

from app.core.config import settings
from app.schemas.evaluation_run_api import EvaluationRunEntryResponse
from app.schemas.judges import SummaryJudgement
from app.services.metrics.fact_level_judges import MAIN_JUDGE
from calibration.agreement_stats import cluster_bootstrap_interval
from calibration.compare_judges import RunWithEntries, fetch_runs, run_model
from calibration.run_grid import authenticated_client

log = structlog.get_logger()

METRICS = (
    "faithfulness",
    "completeness",
    "conciseness",
    "coherence",
    "rouge1",
    "rouge2",
    "rougeL",
    "meteor",
    "words",
)
JUDGE_METRICS = ("faithfulness", "completeness", "conciseness", "coherence")
REFERENCE_METRICS = ("rouge1", "rouge2", "rougeL", "meteor")
OPUS_SET_PREFIX = "e3-opus-"
HUMAN_GOLDEN = "golden (human)"
OPUS_GOLDEN = "golden (Opus)"
ALL_SETS = "all"
RESULTS_MARKDOWN = "e3_results.md"
RESULTS_CSV = "e3_results.csv"


@dataclass(frozen=True)
class ResultRow:
    set_name: str
    summaries: str
    metric: str
    mean: float
    n: int
    ci_low: float | None
    ci_high: float | None


type ValuesByGroup = dict[
    tuple[str, str, str], list[float]
]  # (set_name, summaries, metric) -> per-summary values


def result_rows(runs: list[RunWithEntries], judge_model: str) -> list[ResultRow]:
    values: ValuesByGroup = defaultdict(list)
    golden_seen: set[tuple[str, str]] = set()
    for run_with_entries in runs:
        set_name = run_with_entries.run.evaluation_set_name
        is_opus_set = set_name.startswith(OPUS_SET_PREFIX)
        report_set = set_name.removeprefix(OPUS_SET_PREFIX)
        golden_label = OPUS_GOLDEN if is_opus_set else HUMAN_GOLDEN
        for entry in run_with_entries.entries:
            if entry.ai_summary is None:
                continue
            if not is_opus_set:
                model = run_model(run_with_entries.run)
                _add_ai_values(values, report_set, model, entry, entry.ai_summary, judge_model)
            is_new_golden = (set_name, entry.entry_id) not in golden_seen
            if is_new_golden and entry.golden_summary is not None:
                golden_seen.add((set_name, entry.entry_id))
                _add_golden_values(
                    values, report_set, golden_label, entry, entry.golden_summary, judge_model
                )
    _add_pooled_values(values)
    return [_row(key, group_values) for key, group_values in sorted(values.items())]


def write_results(data_dir: Path, rows: list[ResultRow]) -> tuple[Path, Path]:
    markdown_path = data_dir / RESULTS_MARKDOWN
    csv_path = data_dir / RESULTS_CSV
    markdown_path.write_text("\n".join(_markdown(rows)), "utf-8")
    with csv_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=[field.name for field in fields(ResultRow)])
        writer.writeheader()
        writer.writerows(asdict(row) for row in rows)
    return markdown_path, csv_path


# --- per-summary values --------------------------------------------------------------------------


def _add_ai_values(
    values: ValuesByGroup,
    set_name: str,
    model: str,
    entry: EvaluationRunEntryResponse,
    ai_summary: str,
    judge_model: str,
) -> None:
    judgements = [] if entry.ai_metrics is None else entry.ai_metrics.judges
    _add_judge_values(values, set_name, model, judgements, judge_model)
    if entry.cross_metrics is not None:
        for metric in REFERENCE_METRICS:
            value = getattr(entry.cross_metrics, metric)
            if value is not None:
                values[(set_name, model, metric)].append(value)
    values[(set_name, model, "words")].append(_word_count(ai_summary))


def _add_golden_values(
    values: ValuesByGroup,
    set_name: str,
    label: str,
    entry: EvaluationRunEntryResponse,
    golden_summary: str,
    judge_model: str,
) -> None:
    _add_judge_values(values, set_name, label, entry.golden_judges, judge_model)
    values[(set_name, label, "words")].append(_word_count(golden_summary))


def _add_judge_values(
    values: ValuesByGroup,
    set_name: str,
    summaries: str,
    judgements: list[SummaryJudgement],
    judge_model: str,
) -> None:
    judgement = _usable_judgement(judgements, judge_model)
    if judgement is None or judgement.fact_level is None or judgement.coherence is None:
        return  # unusable or missing verdict: left out of the judge metrics' n
    scores = judgement.fact_level.scores
    values[(set_name, summaries, "faithfulness")].append(scores.faithfulness)
    values[(set_name, summaries, "completeness")].append(scores.completeness)
    values[(set_name, summaries, "conciseness")].append(scores.conciseness)
    values[(set_name, summaries, "coherence")].append(
        1.0 if judgement.coherence.judgement.coherent else 0.0
    )


def _usable_judgement(
    judgements: list[SummaryJudgement], judge_model: str
) -> SummaryJudgement | None:
    for judgement in judgements:
        if (
            judgement.judge_model == judge_model
            and judgement.error is None
            and judgement.fact_level is not None
            and judgement.coherence is not None
        ):
            return judgement
    return None


def _add_pooled_values(values: ValuesByGroup) -> None:
    pooled: ValuesByGroup = defaultdict(list)
    for (_, summaries, metric), group_values in values.items():
        pooled[(ALL_SETS, summaries, metric)].extend(group_values)
    values.update(pooled)


def _word_count(text: str) -> int:
    return len(text.split())


def _row(key: tuple[str, str, str], group_values: list[float]) -> ResultRow:
    set_name, summaries, metric = key
    interval = cluster_bootstrap_interval(group_values, _mean_or_none)
    return ResultRow(
        set_name=set_name,
        summaries=summaries,
        metric=metric,
        mean=fmean(group_values),
        n=len(group_values),
        ci_low=None if interval is None else interval[0],
        ci_high=None if interval is None else interval[1],
    )


def _mean_or_none(sample: Sequence[float]) -> float | None:
    return fmean(sample) if sample else None


# --- markdown ------------------------------------------------------------------------------------


def _markdown(rows: list[ResultRow]) -> list[str]:
    set_names = [*sorted({row.set_name for row in rows} - {ALL_SETS}), ALL_SETS]
    lines = [
        "# E3 results",
        "",
        "Cell: mean [95% bootstrap interval over summaries] (n). Judge metrics are shares in 0–1; words is a count.",  # noqa: RUF001 - en dash is the range sign
    ]
    for metric in METRICS:
        metric_rows = {(row.summaries, row.set_name): row for row in rows if row.metric == metric}
        if not metric_rows:
            continue
        labels = sorted({summaries for summaries, _ in metric_rows})
        lines += ["", f"## {metric}", "", f"| summaries | {' | '.join(set_names)} |"]
        lines.append("|---|" + "---:|" * len(set_names))
        for label in labels:
            cells = [_cell(metric_rows.get((label, set_name))) for set_name in set_names]
            lines.append(f"| {label} | {' | '.join(cells)} |")
    return [*lines, ""]


def _cell(row: ResultRow | None) -> str:
    if row is None:
        return "—"
    if row.ci_low is None or row.ci_high is None:
        return f"{_number(row.mean)} (n={row.n})"
    return f"{_number(row.mean)} [{_number(row.ci_low)}–{_number(row.ci_high)}] (n={row.n})"  # noqa: RUF001 - en dash is the range sign


def _number(value: float) -> str:
    return f"{value:.0f}" if abs(value) >= 10 else f"{value:.3f}"


def main() -> None:
    """Fetch the given runs and write e3_results.md and e3_results.csv into CALIBRATION_DATA_DIR."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", nargs="+", required=True, help="evaluation run ids")
    parser.add_argument("--judge", default=MAIN_JUDGE.model_id(), metavar="PROVIDER:MODEL")
    parser.add_argument("--api-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()

    if settings.calibration_data_dir is None:
        raise SystemExit("set CALIBRATION_DATA_DIR")
    client = authenticated_client(args.api_url, settings.auth_secret.get_secret_value())
    rows = result_rows(fetch_runs(client, args.runs), args.judge)
    markdown_path, csv_path = write_results(settings.calibration_data_dir, rows)
    log.info("e3 results written", markdown=str(markdown_path), csv=str(csv_path), rows=len(rows))


if __name__ == "__main__":
    main()

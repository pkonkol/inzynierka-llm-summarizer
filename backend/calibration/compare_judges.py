"""E3: compare two judges on the same runs: scores per model and judge, self-preference, agreement, disagreements to label."""

from __future__ import annotations

import argparse
import random
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import fmean
from typing import Literal

import httpx

from app.core.config import settings
from app.schemas.calibration_api import DisagreementItem, DisagreementMetric, DisagreementSample
from app.schemas.evaluation_run_api import (
    EvaluationRunEntryResponse,
    EvaluationRunResponse,
    JudgeScoreSummary,
)
from app.schemas.judges import CoherenceResult, FactLevelResult, SummaryJudgement
from app.services.calibration_files import read_disagreements, read_labels, write_disagreements
from app.services.metrics.fact_level_judges import MAIN_JUDGE, SECOND_JUDGE
from calibration.agreement_stats import (
    cluster_bootstrap_interval,
    cluster_jackknife_interval,
    cohen_kappa,
    gwet_ac1,
    wilson_interval,
)
from calibration.run_grid import RESEARCH_API, authenticated_client, fetch_entries, fetch_run

REPORT_FILE = "judge_comparison_e3_smoke.md"

AtomMetric = Literal["faithfulness", "carries key fact", "key fact present", "coherence"]
Criterion = Literal["faithfulness", "completeness", "conciseness", "coherence"]
LABELLED_METRICS: tuple[AtomMetric, ...] = ("faithfulness", "key fact present")
_LABELLED: dict[
    AtomMetric, tuple[DisagreementMetric, str]
] = {  # metric → (labelled metric, item id prefix)
    "faithfulness": ("faithfulness", "faith"),
    "key fact present": ("key fact present", "keyfact"),
}
_CRITERION_FIELD: dict[Criterion, str] = {
    "faithfulness": "faithfulness_mean",
    "completeness": "completeness_mean",
    "conciseness": "conciseness_mean",
    "coherence": "coherent_share",
}


@dataclass(frozen=True)
class RunWithEntries:
    run: EvaluationRunResponse
    entries: list[EvaluationRunEntryResponse]


@dataclass(frozen=True)
class PairedAtom:
    metric: AtomMetric
    cluster: tuple[str, str]  # (evaluation set name, entry_id): one source
    origin: Literal["ai", "golden"]
    run_id: str | None  # None for golden
    generator: str | None  # provider:name of the run's model for ai, None for golden
    index: int  # sentence or key fact index; 0 for coherence
    first: bool
    second: bool


@dataclass(frozen=True)
class SelfPreferenceRow:
    criterion: Criterion
    own_gap: float | None
    golden_gap: float | None
    difference_in_differences: float | None
    other_models_gap: float | None


def run_model(run: EvaluationRunResponse) -> str:
    return f"{run.model_provider}:{run.model_name}"


# --- agreement atoms ---------------------------------------------------------------------------


def paired_atoms(
    runs: list[RunWithEntries], first_judge: str, second_judge: str
) -> list[PairedAtom]:
    """Every verdict both judges gave on the same summary; a golden summary counts once per set entry."""
    atoms: list[PairedAtom] = []
    golden_seen: set[tuple[str, str]] = set()
    for run_with_entries in runs:
        run = run_with_entries.run
        for entry in run_with_entries.entries:
            cluster = (run.evaluation_set_name, entry.entry_id)
            if entry.ai_metrics is not None:
                pair = _usable_pair(entry.ai_metrics.judges, first_judge, second_judge)
                if pair is not None:
                    atoms += _summary_atoms(*pair, cluster, "ai", run.id, run_model(run))
            if cluster in golden_seen:
                continue
            golden_seen.add(cluster)
            pair = _usable_pair(entry.golden_judges, first_judge, second_judge)
            if pair is not None:
                atoms += _summary_atoms(*pair, cluster, "golden", None, None)
    return atoms


def _usable_pair(
    judgements: list[SummaryJudgement], first_judge: str, second_judge: str
) -> tuple[SummaryJudgement, SummaryJudgement] | None:
    by_judge = {
        judgement.judge_model: judgement
        for judgement in judgements
        if judgement.error is None and judgement.fact_level and judgement.coherence
    }
    if first_judge not in by_judge or second_judge not in by_judge:
        return None
    return by_judge[first_judge], by_judge[second_judge]


def _summary_atoms(
    first: SummaryJudgement,
    second: SummaryJudgement,
    cluster: tuple[str, str],
    origin: Literal["ai", "golden"],
    run_id: str | None,
    generator: str | None,
) -> list[PairedAtom]:
    if first.sentences != second.sentences:
        raise ValueError(f"{cluster}: the judges saw different sentence splits")

    def atom(
        metric: AtomMetric, index: int, first_verdict: bool, second_verdict: bool
    ) -> PairedAtom:
        return PairedAtom(
            metric, cluster, origin, run_id, generator, index, first_verdict, second_verdict
        )

    first_fact, second_fact = _fact_level(first), _fact_level(second)
    first_faithful, second_faithful = (
        _faithful_by_sentence(first_fact),
        _faithful_by_sentence(second_fact),
    )
    first_carried, second_carried = _carried_sentences(first_fact), _carried_sentences(second_fact)
    first_present, second_present = (
        _present_by_keyfact(first_fact),
        _present_by_keyfact(second_fact),
    )
    sentence_indices = range(len(first.sentences))
    return [
        *(atom("faithfulness", i, first_faithful[i], second_faithful[i]) for i in sentence_indices),
        *(
            atom("carries key fact", i, i in first_carried, i in second_carried)
            for i in sentence_indices
        ),
        *(
            atom("key fact present", i, first_present[i], second_present[i])
            for i in sorted(first_present)
        ),
        atom(
            "coherence",
            0,
            _coherence(first).judgement.coherent,
            _coherence(second).judgement.coherent,
        ),
    ]


def _fact_level(judgement: SummaryJudgement) -> FactLevelResult:
    if judgement.fact_level is None:
        raise ValueError(f"{judgement.judge_model}: judgement without fact-level verdicts")
    return judgement.fact_level


def _coherence(judgement: SummaryJudgement) -> CoherenceResult:
    if judgement.coherence is None:
        raise ValueError(f"{judgement.judge_model}: judgement without a coherence verdict")
    return judgement.coherence


def _faithful_by_sentence(fact_level: FactLevelResult) -> dict[int, bool]:
    return {
        verdict.sentence_index: verdict.faithful for verdict in fact_level.faithfulness.sentences
    }


def _carried_sentences(fact_level: FactLevelResult) -> set[int]:
    return {
        index
        for match in fact_level.alignment.keyfacts
        if match.present
        for index in match.sentence_indices
    }


def _present_by_keyfact(fact_level: FactLevelResult) -> dict[int, bool]:
    return {match.keyfact_index: match.present for match in fact_level.alignment.keyfacts}


# --- disagreements -----------------------------------------------------------------------------


def sample_disagreements(
    atoms: list[PairedAtom], limit: int = 120, seed: int = 0
) -> list[PairedAtom]:
    """Every faithfulness disagreement first, then key-fact-present ones to fill up to the limit."""
    rng = random.Random(seed)
    chosen: list[PairedAtom] = []
    for metric in LABELLED_METRICS:
        disagreements = [
            atom for atom in atoms if atom.metric == metric and atom.first != atom.second
        ]
        room = limit - len(chosen)
        chosen += rng.sample(disagreements, min(room, len(disagreements)))
    return chosen


def disagreement_items(
    client: httpx.Client,
    chosen: list[PairedAtom],
    runs: list[RunWithEntries],
    first_judge: str,
) -> list[DisagreementItem]:
    """The texts the author needs next to each disagreement: source, summary sentences, key fact."""
    ai_entries = {
        (run_with_entries.run.id, entry.entry_id): entry
        for run_with_entries in runs
        for entry in run_with_entries.entries
    }
    golden_entries = {  # any run of the set carries the set entry's golden judgements
        (run_with_entries.run.evaluation_set_name, entry.entry_id): entry
        for run_with_entries in runs
        for entry in run_with_entries.entries
    }
    set_ids = {
        run_with_entries.run.evaluation_set_name: run_with_entries.run.evaluation_set_id
        for run_with_entries in runs
    }
    source_texts: dict[tuple[str, str], str] = {}
    items = []
    for atom in chosen:
        set_name, entry_id = atom.cluster
        if atom.run_id is None:
            entry = golden_entries[atom.cluster]
            judgements = entry.golden_judges
        else:
            entry = ai_entries[(atom.run_id, entry_id)]
            judgements = _ai_judgements(entry)
        sentences = next(
            judgement.sentences for judgement in judgements if judgement.judge_model == first_judge
        )
        if atom.cluster not in source_texts:
            source_texts[atom.cluster] = _input_text(client, set_ids[set_name], entry_id)
        items.append(
            DisagreementItem(
                item_id=_item_id(atom),
                metric=_LABELLED[atom.metric][0],
                set_name=set_name,
                entry_id=entry_id,
                source_text=source_texts[atom.cluster],
                sentences=sentences,
                keyfact=_keyfact_text(entry, atom),
                index=atom.index,
                origin=atom.origin,
                generator=atom.generator,
                run_id=atom.run_id,
                first_verdict=atom.first,
                second_verdict=atom.second,
            )
        )
    return items


def _ai_judgements(entry: EvaluationRunEntryResponse) -> list[SummaryJudgement]:
    if entry.ai_metrics is None:
        raise ValueError(f"entry {entry.entry_id} has no AI judgements")
    return entry.ai_metrics.judges


def _keyfact_text(entry: EvaluationRunEntryResponse, atom: PairedAtom) -> str | None:
    if atom.metric != "key fact present":
        return None
    if entry.keyfacts is None:
        raise ValueError(f"entry {entry.entry_id} was judged without key facts")
    return entry.keyfacts.keyfacts[atom.index]


def _item_id(atom: PairedAtom) -> str:
    prefix = _LABELLED[atom.metric][1]
    return f"{prefix}.{atom.run_id or 'golden'}.{atom.cluster[1]}.{atom.index}"


def _input_text(client: httpx.Client, set_id: str, entry_id: str) -> str:
    response = client.get(f"{RESEARCH_API}/evaluation-sets/{set_id}/entries/{entry_id}/input-text")
    response.raise_for_status()
    return response.json()["input_text"]


# --- scores per model and self-preference -------------------------------------------------------


def self_preference(
    runs: list[EvaluationRunResponse], generator_judge: str, reference_judge: str
) -> list[SelfPreferenceRow]:
    """How much more the generator's own judge likes its summaries than the reference judge does.

    The gap on golden summaries of the same runs removes the judge's general leniency;
    the gap on other models' summaries is shown too, but a reference judge of the same family as
    those models inflates it.
    """
    judged_by_both = [
        run
        for run in runs
        if _side(run, generator_judge, "ai") and _side(run, reference_judge, "ai")
    ]
    own_runs = [run for run in judged_by_both if run_model(run) == generator_judge]
    other_runs = [run for run in judged_by_both if run_model(run) != generator_judge]
    rows = []
    for criterion in _CRITERION_FIELD:
        own_gap = _gap(own_runs, criterion, generator_judge, reference_judge, "ai")
        golden_gap = _gap(own_runs, criterion, generator_judge, reference_judge, "golden")
        rows.append(
            SelfPreferenceRow(
                criterion=criterion,
                own_gap=own_gap,
                golden_gap=golden_gap,
                difference_in_differences=None
                if own_gap is None or golden_gap is None
                else own_gap - golden_gap,
                other_models_gap=_gap(
                    other_runs, criterion, generator_judge, reference_judge, "ai"
                ),
            )
        )
    return rows


def _side(
    run: EvaluationRunResponse, judge: str, side: Literal["ai", "golden"]
) -> JudgeScoreSummary | None:
    for aggregate in run.judge_aggregates:
        if aggregate.judge_model == judge:
            return aggregate.ai if side == "ai" else aggregate.golden
    return None


def _criterion_mean(
    runs: list[EvaluationRunResponse],
    criterion: Criterion,
    judge: str,
    side: Literal["ai", "golden"],
) -> float | None:
    """Equal weight per run; runs without a value for this criterion are left out."""
    values = [
        value
        for run in runs
        if (summary := _side(run, judge, side)) is not None
        and (value := getattr(summary, _CRITERION_FIELD[criterion])) is not None
    ]
    return fmean(values) if values else None


def _gap(
    runs: list[EvaluationRunResponse],
    criterion: Criterion,
    first_judge: str,
    second_judge: str,
    side: Literal["ai", "golden"],
) -> float | None:
    first_mean = _criterion_mean(runs, criterion, first_judge, side)
    second_mean = _criterion_mean(runs, criterion, second_judge, side)
    return None if first_mean is None or second_mean is None else first_mean - second_mean


def model_judge_table(runs: list[EvaluationRunResponse]) -> list[str]:
    """AI means per model and judge, averaged over the model's runs with equal weight; golden rows per judge."""
    judges = sorted({aggregate.judge_model for run in runs for aggregate in run.judge_aggregates})
    models = sorted({run_model(run) for run in runs})
    lines = [
        "| summaries | judge | runs | faithfulness | completeness | conciseness | coherent |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    groups: list[tuple[str, list[EvaluationRunResponse], Literal["ai", "golden"]]] = [
        (model, [run for run in runs if run_model(run) == model], "ai") for model in models
    ]
    groups.append(("golden (human)", runs, "golden"))
    for label, group_runs, side in groups:
        for judge in judges:
            judged = [run for run in group_runs if _side(run, judge, side) is not None]
            if not judged:
                lines.append(f"| {label} | {_short(judge)} | 0 | — | — | — | — |")
                continue
            means = [
                _percent(_criterion_mean(judged, criterion, judge, side))
                for criterion in _CRITERION_FIELD
            ]
            lines.append(f"| {label} | {_short(judge)} | {len(judged)} | {' | '.join(means)} |")
    return lines


# --- report ------------------------------------------------------------------------------------


def write_report(
    data_dir: Path, runs: list[RunWithEntries], first_judge: str, second_judge: str
) -> Path:
    run_responses = [run_with_entries.run for run_with_entries in runs]
    atoms = paired_atoms(runs, first_judge, second_judge)
    lines = [
        "# Judge comparison · E3 smoke",
        "",
        f"First judge {first_judge}, second judge {second_judge}; {len(runs)} runs, "
        f"{len({atom.cluster for atom in atoms})} sources with verdicts from both.",
        "",
        "## Scores per model and judge",
        "",
        *model_judge_table(run_responses),
        "",
        "## Self-preference of the first judge",
        "",
        "Gap = first judge minus second judge, in percentage points. Main result: difference-in-differences, "
        "the gap on the first judge's own summaries minus the gap on the golden summaries of the same entries. "
        "The gap on other models' summaries is inflated when they share the second judge's family.",
        "",
        *_self_preference_table(self_preference(run_responses, first_judge, second_judge)),
        "",
        "## Agreement between the judges",
        "",
        "Wilson treats atoms as independent; bootstrap and jackknife resample whole sources.",
        "",
        *_agreement_table(atoms),
        "",
    ]
    lines += _author_verdict_section(data_dir)
    path = data_dir / REPORT_FILE
    path.write_text("\n".join(lines), "utf-8")
    return path


def _self_preference_table(rows: list[SelfPreferenceRow]) -> list[str]:
    lines = [
        "| criterion | gap on own summaries | gap on golden | difference-in-differences | gap on other models |",
        "|---|---:|---:|---:|---:|",
    ]
    lines += [
        f"| {row.criterion} | {_points(row.own_gap)} | {_points(row.golden_gap)} | "
        f"{_points(row.difference_in_differences)} | {_points(row.other_models_gap)} |"
        for row in rows
    ]
    return lines


def _agreement_table(atoms: list[PairedAtom]) -> list[str]:
    lines = [
        "| metric | summaries | atoms | sources | agreement (95% CI) | Cohen's κ (boot · jack) | Gwet's AC1 | True: first / second |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    metrics: list[AtomMetric] = [
        "faithfulness",
        "carries key fact",
        "key fact present",
        "coherence",
    ]
    for metric in metrics:
        for subset in ("all", "ai", "golden"):
            chosen = [
                atom for atom in atoms if atom.metric == metric and subset in ("all", atom.origin)
            ]
            if chosen:
                lines.append(_agreement_row(metric, subset, chosen))
    return lines


def _agreement_row(metric: str, subset: str, atoms: list[PairedAtom]) -> str:
    by_source: dict[tuple[str, str], list[PairedAtom]] = defaultdict(list)
    for atom in atoms:
        by_source[atom.cluster].append(atom)
    clusters = list(by_source.values())
    first = [atom.first for atom in atoms]
    second = [atom.second for atom in atoms]
    agreed = sum(a == b for a, b in zip(first, second, strict=True))
    agreement = (
        f"{agreed / len(atoms):.0%} (Wilson {_interval(wilson_interval(agreed, len(atoms)))} · "
        f"boot {_interval(cluster_bootstrap_interval(clusters, _agreement_share))} · "
        f"jack {_interval(cluster_jackknife_interval(clusters, _agreement_share))})"
    )
    kappa = (
        f"{_decimal(cohen_kappa(first, second))} "
        f"({_bounds(cluster_bootstrap_interval(clusters, _kappa_of_clusters))} · "
        f"{_bounds(cluster_jackknife_interval(clusters, _kappa_of_clusters))})"
    )
    shares = f"{sum(first) / len(atoms):.0%} / {sum(second) / len(atoms):.0%}"
    return (
        f"| {metric} | {subset} | {len(atoms)} | {len(clusters)} | {agreement} | {kappa} | "
        f"{_decimal(gwet_ac1(first, second))} | {shares} |"
    )


def _agreement_share(clusters: Sequence[list[PairedAtom]]) -> float | None:
    atoms = [atom for cluster in clusters for atom in cluster]
    return sum(atom.first == atom.second for atom in atoms) / len(atoms) if atoms else None


def _kappa_of_clusters(clusters: Sequence[list[PairedAtom]]) -> float | None:
    atoms = [atom for cluster in clusters for atom in cluster]
    return cohen_kappa([atom.first for atom in atoms], [atom.second for atom in atoms])


def _author_verdict_section(data_dir: Path) -> list[str]:
    """Which judge the author sided with on the disagreements labelled so far."""
    labels = read_labels().disagreements
    if not labels:
        return []
    sample = read_disagreements(data_dir)
    labelled = [(item, labels[item.item_id]) for item in sample.items if item.item_id in labels]
    lines = [
        "## Disagreements labelled by the author",
        "",
        f"{len(labelled)} of {len(sample.items)} items labelled. Unclear items are left out of the shares.",
        "",
        f"| metric | summaries | labelled | unclear | {_short(sample.first_judge)} right | {_short(sample.second_judge)} right |",
        "|---|---|---:|---:|---:|---:|",
    ]
    groups: dict[str, Callable[[DisagreementItem], bool]] = {
        "first judge's own": lambda item: item.generator == sample.first_judge,
        "other AI": lambda item: item.origin == "ai" and item.generator != sample.first_judge,
        "golden": lambda item: item.origin == "golden",
    }
    for metric in LABELLED_METRICS:
        for group, belongs in groups.items():
            chosen = [
                (item, verdict)
                for item, verdict in labelled
                if item.metric == metric and belongs(item)
            ]
            if not chosen:
                continue
            decided = [(item, verdict) for item, verdict in chosen if verdict is not None]
            first_right = sum(item.first_verdict == verdict for item, verdict in decided)
            lines.append(
                f"| {metric} | {group} | {len(chosen)} | {len(chosen) - len(decided)} | "
                f"{_count_share(first_right, len(decided))} | {_count_share(len(decided) - first_right, len(decided))} |"
            )
    lines.append("")
    return lines


# --- formatting --------------------------------------------------------------------------------


def _short(model_id: str) -> str:
    return model_id.split("/")[-1]


def _percent(value: float | None) -> str:
    return "—" if value is None else f"{value:.0%}"


def _points(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:+.1f}"


def _decimal(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f}"


def _bounds(bounds: tuple[float, float] | None) -> str:
    return "—" if bounds is None else f"{bounds[0]:.2f}–{bounds[1]:.2f}"  # noqa: RUF001 - en dash is the range sign


def _interval(bounds: tuple[float, float] | None) -> str:
    if bounds is None:
        return "—"
    low, high = (
        min(max(bound, 0.0), 1.0) for bound in bounds
    )  # a proportion; jackknife can overshoot
    return f"{low * 100:.0f}–{high * 100:.0f}"  # noqa: RUF001 - en dash is the range sign


def _count_share(count: int, total: int) -> str:
    return "—" if total == 0 else f"{count} ({count / total:.0%})"


# --- CLI ---------------------------------------------------------------------------------------


def fetch_runs(client: httpx.Client, run_ids: list[str]) -> list[RunWithEntries]:
    return [
        RunWithEntries(fetch_run(client, run_id), fetch_entries(client, run_id))
        for run_id in run_ids
    ]


def main() -> None:
    """argparse subcommands `report` and `disagreements`."""
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    report_command = subcommands.add_parser("report", help=f"write {REPORT_FILE}")
    disagreements_command = subcommands.add_parser(
        "disagreements", help="sample disagreements for the labelling page (once)"
    )
    disagreements_command.add_argument("--limit", type=int, default=120)
    disagreements_command.add_argument("--seed", type=int, default=0)
    for command in (report_command, disagreements_command):
        command.add_argument("--runs", nargs="+", required=True, help="evaluation run ids")
        command.add_argument(
            "--first-judge", default=MAIN_JUDGE.model_id(), metavar="PROVIDER:MODEL"
        )
        command.add_argument(
            "--second-judge", default=SECOND_JUDGE.model_id(), metavar="PROVIDER:MODEL"
        )
        command.add_argument("--api-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()

    if settings.calibration_data_dir is None:
        raise SystemExit("set CALIBRATION_DATA_DIR")
    client = authenticated_client(args.api_url, settings.auth_secret.get_secret_value())
    runs = fetch_runs(client, args.runs)
    if args.command == "report":
        print(
            f"report: {write_report(settings.calibration_data_dir, runs, args.first_judge, args.second_judge)}"
        )
        return

    atoms = paired_atoms(runs, args.first_judge, args.second_judge)
    chosen = sample_disagreements(atoms, args.limit, args.seed)
    sample = DisagreementSample(
        first_judge=args.first_judge,
        second_judge=args.second_judge,
        items=disagreement_items(client, chosen, runs, args.first_judge),
    )
    print(
        f"disagreements: {write_disagreements(settings.calibration_data_dir, sample)} ({len(sample.items)} items)"
    )


if __name__ == "__main__":
    main()

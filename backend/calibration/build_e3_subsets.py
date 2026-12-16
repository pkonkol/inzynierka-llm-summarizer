"""Pick the E3 evaluation subsets: 50 entries per set, none of them a calibration source, and a 12-entry smoke cut of each."""

from __future__ import annotations

import argparse
import random
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path

import structlog

from app.core.config import settings
from app.schemas.calibration_api import CalibrationSample
from app.schemas.evaluation_set_api import EvaluationSetEntryImport, EvaluationSetImportRequest
from app.services.calibration_files import REPO_ROOT, read_sample

log = structlog.get_logger(__name__)

SUBSET_SIZE = 50
SMOKE_SIZE = 12
SEED = 20261107
PSC_CELLS = [(kind, percent) for kind in ("abstract", "extract") for percent in (5, 10, 20)]
PSC_ANNOTATORS = "abcdefghijk"
ENGLISH_SETS = {
    "cnn_dailymail": REPO_ROOT / "data" / "evaluation_set_cnn_dailymail.json",
    "curation": REPO_ROOT / "data" / "evaluation_set_curation.json",
    "gumsum": REPO_ROOT / "data" / "evaluation_set_gumsum.json",
}
PSC_DATA_DIR = REPO_ROOT / "data" / "psc"


def calibration_texts(sample: CalibrationSample) -> set[str]:
    """Input texts of every calibration source, for exclusion."""
    return {source.input_text for source in sample.sources}


def sample_english_set(
    set_file: Path, excluded: set[str], rng: random.Random
) -> list[EvaluationSetEntryImport]:
    """50 entries without calibration texts; GUMSum stratified by genre."""
    evaluation_set = read_set(set_file)
    candidates = [entry for entry in evaluation_set.entries if entry.input_text not in excluded]
    if evaluation_set.name != "gumsum":
        return rng.sample(candidates, SUBSET_SIZE)

    entries_by_genre: dict[str, list[EvaluationSetEntryImport]] = defaultdict(list)
    for entry in candidates:
        entries_by_genre[gumsum_genre(entry.url)].append(entry)
    return _take_round_robin(entries_by_genre, rng)


def gumsum_genre(url: str) -> str:
    """`gumsum:GUM_news_asylum` → `news`."""
    return url.removeprefix("gumsum:GUM_").split("_", 1)[0]


def _take_round_robin(
    groups: dict[str, list[EvaluationSetEntryImport]], rng: random.Random
) -> list[EvaluationSetEntryImport]:
    shuffled_groups = {
        name: rng.sample(entries, len(entries)) for name, entries in sorted(groups.items())
    }
    taken: list[EvaluationSetEntryImport] = []
    while len(taken) < SUBSET_SIZE:
        if not any(shuffled_groups.values()):
            raise ValueError(f"only {len(taken)} candidates, expected {SUBSET_SIZE}")
        for entries in shuffled_groups.values():
            if entries and len(taken) < SUBSET_SIZE:
                taken.append(entries.pop())
    return taken


def sample_psc(
    psc_sets_dir: Path, excluded: set[str], rng: random.Random
) -> list[EvaluationSetEntryImport]:
    """50 distinct texts spread over PSC_CELLS, annotators a-k taken in turn across all cells."""
    taken: list[EvaluationSetEntryImport] = []
    taken_texts: set[str] = set()
    annotator_turn = 0

    for (kind, percent), cell_size in zip(PSC_CELLS, psc_cell_sizes(), strict=True):
        for _ in range(cell_size):
            annotator = PSC_ANNOTATORS[annotator_turn % len(PSC_ANNOTATORS)]
            annotator_turn += 1
            annotator_file = psc_sets_dir / f"psc-{kind}-{annotator}-{percent}.json"
            candidates = [
                entry
                for entry in read_set(annotator_file).entries
                if entry.input_text not in excluded and entry.input_text not in taken_texts
            ]
            if not candidates:
                raise ValueError(f"{annotator_file.name}: no unused non-calibration texts left")
            chosen = rng.choice(candidates)
            taken_texts.add(chosen.input_text)
            taken.append(
                chosen.model_copy(
                    update={"title": f"[{kind}-{percent}-{annotator}] {chosen.title}"}
                )
            )
    return taken


def psc_cell_sizes() -> list[int]:
    """9, 9, 8, 8, 8, 8: the remainder of 50 / 6 goes to the first cells."""
    base, remainder = divmod(SUBSET_SIZE, len(PSC_CELLS))
    return [base + 1 if index < remainder else base for index in range(len(PSC_CELLS))]


def psc_cell(title: str) -> str:
    """`[abstract-10-c] Tytuł` → `abstract-10`."""
    variant = title.removeprefix("[").split("]", 1)[0]
    kind, percent, _annotator = variant.split("-")
    return f"{kind}-{percent}"


def smoke_subset(
    name: str, entries: list[EvaluationSetEntryImport]
) -> list[EvaluationSetEntryImport]:
    """12 entries of an E3 subset that reach the length extremes: PSC 2 per cell, GUMSum 1 per genre, others spread by length."""
    if name == "psc":
        smoke = _smoke_psc(entries)
    elif name == "gumsum":
        smoke = _smoke_gumsum(entries)
    else:
        smoke = spread_by_length(entries, SMOKE_SIZE)
    if len(smoke) != SMOKE_SIZE:
        raise ValueError(f"{name}: smoke cut has {len(smoke)} entries, expected {SMOKE_SIZE}")
    return smoke


def spread_by_length(
    entries: list[EvaluationSetEntryImport], count: int
) -> list[EvaluationSetEntryImport]:
    """`count` entries at evenly spaced ranks of input word count, shortest and longest included."""
    by_length = sorted(entries, key=_word_count)
    last_rank = len(by_length) - 1
    return [by_length[round(index * last_rank / (count - 1))] for index in range(count)]


def _smoke_psc(entries: list[EvaluationSetEntryImport]) -> list[EvaluationSetEntryImport]:
    """Shortest and longest text of each PSC cell."""
    entries_by_cell = _group(entries, lambda entry: psc_cell(entry.title))
    return [
        picked
        for cell_entries in entries_by_cell.values()
        for picked in (min(cell_entries, key=_word_count), max(cell_entries, key=_word_count))
    ]


def _smoke_gumsum(entries: list[EvaluationSetEntryImport]) -> list[EvaluationSetEntryImport]:
    """One entry per genre: the overall shortest and longest texts for their genres, the median elsewhere."""
    extremes = [min(entries, key=_word_count), max(entries, key=_word_count)]
    picked: list[EvaluationSetEntryImport] = []
    for genre, genre_entries in _group(entries, lambda entry: gumsum_genre(entry.url)).items():
        genre_extremes = [entry for entry in extremes if gumsum_genre(entry.url) == genre]
        if len(genre_extremes) > 1:
            raise ValueError(f"gumsum: shortest and longest text are both in genre {genre}")
        by_length = sorted(genre_entries, key=_word_count)
        picked.append(genre_extremes[0] if genre_extremes else by_length[len(by_length) // 2])
    return picked


def _group(
    entries: list[EvaluationSetEntryImport], key: Callable[[EvaluationSetEntryImport], str]
) -> dict[str, list[EvaluationSetEntryImport]]:
    groups: dict[str, list[EvaluationSetEntryImport]] = defaultdict(list)
    for entry in entries:
        groups[key(entry)].append(entry)
    return dict(sorted(groups.items()))


def _word_count(entry: EvaluationSetEntryImport) -> int:
    return len(entry.input_text.split())


def read_set(path: Path) -> EvaluationSetImportRequest:
    return EvaluationSetImportRequest.model_validate_json(path.read_text("utf-8"))


def subset_name(set_name: str) -> str:
    return f"e3-{set_name}-50"


def reference_outgrows_input(input_text: str, golden_summary: str) -> bool:
    """A reference longer than half its input text summarises more than the input holds: the input is a fragment."""
    return len(golden_summary.split()) > len(input_text.split()) / 2


def _warn_about_fragment_inputs(name: str, entries: list[EvaluationSetEntryImport]) -> None:
    for entry in entries:
        if entry.golden_summary is not None and reference_outgrows_input(
            entry.input_text, entry.golden_summary
        ):
            log.warning("input is a fragment of the referenced article", set=name, url=entry.url)


def _assert_clean(name: str, entries: list[EvaluationSetEntryImport], excluded: set[str]) -> None:
    texts = [entry.input_text for entry in entries]
    if len(entries) != SUBSET_SIZE:
        raise ValueError(f"{name}: expected {SUBSET_SIZE} entries, got {len(entries)}")
    if len(set(texts)) != len(texts):
        raise ValueError(f"{name}: {len(texts) - len(set(texts))} duplicate texts")
    leaked = excluded.intersection(texts)
    if leaked:
        raise ValueError(f"{name}: {len(leaked)} calibration texts in the subset")


def _set_rng(set_name: str) -> random.Random:
    """Own stream per set, so regenerating one set leaves the others unchanged."""
    return random.Random(f"{SEED}-{set_name}")


def set_data_dir(set_name: str) -> Path:
    """PSC files stay in the gitignored data/psc/, English ones are committed under data/."""
    return PSC_DATA_DIR if set_name == "psc" else REPO_ROOT / "data"


def subset_file(set_name: str) -> Path:
    return set_data_dir(set_name) / f"evaluation_set_e3_{set_name}_50.json"


def smoke_file(set_name: str) -> Path:
    return set_data_dir(set_name) / f"evaluation_set_e3_smoke_{set_name}_12.json"


def write_set(
    path: Path, name: str, language: str, entries: list[EvaluationSetEntryImport]
) -> None:
    """Imported without golden metrics: the judges score references in their own pass."""
    subset = EvaluationSetImportRequest(
        name=name, language=language, entries=entries, compute_golden_metrics=False
    )
    path.write_text(subset.model_dump_json(indent=2), encoding="utf-8")
    log.info("evaluation set file written", path=str(path), entries=len(entries))


def _print_composition(label: str, name: str, entries: list[EvaluationSetEntryImport]) -> None:
    if name == "gumsum":
        groups = Counter(gumsum_genre(entry.url) for entry in entries)
    elif name == "psc":
        groups = Counter(psc_cell(entry.title) for entry in entries)
    else:
        groups = Counter({"all": len(entries)})
    words = [_word_count(entry) for entry in entries]
    print(label, dict(sorted(groups.items())), f"words {min(words)}-{max(words)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--psc-sets-dir",
        type=Path,
        required=True,
        help="PSC_1.0/evaluation_sets with psc-<kind>-<letter>-<percent>.json",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the composition, write nothing"
    )
    args = parser.parse_args()

    if settings.calibration_data_dir is None:
        raise SystemExit("set CALIBRATION_DATA_DIR")
    excluded = calibration_texts(read_sample(settings.calibration_data_dir))
    subsets = {
        name: sample_english_set(path, excluded, _set_rng(name))
        for name, path in ENGLISH_SETS.items()
    }
    subsets["psc"] = sample_psc(args.psc_sets_dir, excluded, _set_rng("psc"))

    smoke_subsets = {name: smoke_subset(name, entries) for name, entries in subsets.items()}

    for name, entries in subsets.items():
        _assert_clean(name, entries, excluded)
        _warn_about_fragment_inputs(name, entries)
        _print_composition(name, name, entries)
        _print_composition(f"{name} smoke", name, smoke_subsets[name])
    if args.dry_run:
        return

    for name, entries in subsets.items():
        language = "pl" if name == "psc" else "en"
        write_set(subset_file(name), subset_name(name), language, entries)
        write_set(smoke_file(name), f"e3-smoke-{name}-12", language, smoke_subsets[name])


if __name__ == "__main__":
    main()

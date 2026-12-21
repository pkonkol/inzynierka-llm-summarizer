import copy
import sys
from collections.abc import Callable
from contextlib import suppress
from unittest.mock import AsyncMock

import pytest
from bson import ObjectId
from pymongo.errors import AutoReconnect

from app.core import mongo
from app.schemas.judges import SummaryJudgement
from app.services import evaluation_run_metrics
from app.services.metrics.fact_level_judges import KEYFACT_MODEL

_RUN_ID = "507f1f77bcf86cd799439011"


async def test_reset_run_judgements_targets_completed_entries_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs_collection = AsyncMock()
    monkeypatch.setattr(
        evaluation_run_metrics, "get_evaluation_runs_collection", lambda: runs_collection
    )

    await evaluation_run_metrics.reset_run_judgements(_RUN_ID, "openrouter:judge")

    query, update = runs_collection.update_one.call_args.args
    assert query == {"_id": ObjectId(_RUN_ID)}
    assert update["$pull"] == {
        "entries.$[completed].ai_metrics.judges": {"judge_model": "openrouter:judge"},
        "entries.$[paired].cross_metrics.pairwise": {"judge_model": "openrouter:judge"},
    }
    assert runs_collection.update_one.call_args.kwargs["array_filters"] == [
        {"completed.status": "completed"},
        {"paired.status": "completed", "paired.cross_metrics": {"$ne": None}},
    ]


async def test_a_failed_reset_marks_the_forced_pass_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    runs_collection = AsyncMock()
    runs_collection.update_one.side_effect = [RuntimeError("mongo down"), None]
    monkeypatch.setattr(
        evaluation_run_metrics, "get_evaluation_runs_collection", lambda: runs_collection
    )
    judge_entries = AsyncMock()
    monkeypatch.setattr(evaluation_run_metrics, "_judge_run_entries", judge_entries)

    with pytest.raises(RuntimeError):
        await evaluation_run_metrics.run_judge_pass(_RUN_ID, "openrouter:judge", force=True)

    status_update = runs_collection.update_one.call_args_list[1].args[1]["$set"]
    assert status_update["aggregate_metrics.judges.status"] == "failed"
    judge_entries.assert_not_awaited()


# ---------------------------------------------------------------- the database drops out for a moment

_JUDGE_MODEL = "openrouter:judge"
_SET_ID = "607f1f77bcf86cd799439001"


class _FakeRunsCollection:
    """The run document in memory; writes can be made to fail with AutoReconnect at the edge."""

    def __init__(self, document: dict) -> None:
        self.document = document
        self.outage_hits: Callable[[dict], bool] | None = None
        self.outage_writes_left = 0
        self.outage_attempts = 0

    def drop_out_on_write_where(self, hits: Callable[[dict], bool], times: int) -> None:
        self.outage_hits = hits
        self.outage_writes_left = times

    async def find_one(self, query: dict, projection: dict | None = None) -> dict:
        document = copy.deepcopy(self.document)
        if projection is not None and "entries.$" in projection:
            document["entries"] = [
                entry
                for entry in document["entries"]
                if entry["entry_id"] == query["entries.entry_id"]
            ][:1]
        return document

    async def update_one(self, query: dict, update: dict, **_: object) -> None:
        if self.outage_hits is not None and self.outage_hits(update):
            self.outage_attempts += 1
            if self.outage_writes_left > 0:
                self.outage_writes_left -= 1
                raise AutoReconnect("primary unreachable")
        entry = next(
            (e for e in self.document["entries"] if e["entry_id"] == query.get("entries.entry_id")),
            None,
        )
        for operator, fields in update.items():
            for path, value in fields.items():
                container, leaf = self._resolve(path, entry)
                if operator == "$set":
                    container[leaf] = copy.deepcopy(value)
                elif operator == "$push":
                    container.setdefault(leaf, []).append(copy.deepcopy(value))
                elif operator == "$pull":
                    container[leaf] = [
                        item
                        for item in container.get(leaf, [])
                        if not all(item.get(key) == wanted for key, wanted in value.items())
                    ]

    def _resolve(self, path: str, entry: dict | None) -> tuple[dict, str]:
        container = self.document
        *parents, leaf = path.split(".")
        if parents[:2] == ["entries", "$"]:
            container, parents = entry, parents[2:]
        for parent in parents:
            container = container.setdefault(parent, {})
        return container, leaf


class _FakeSetsCollection:
    """Serves the set's language, its entries' key facts and, for the one-entry projection, the stored set entry."""

    def __init__(self, set_entry: dict) -> None:
        self.set_entry = set_entry

    async def find_one(self, _query: dict, projection: dict | None = None) -> dict:
        if projection is not None and "entries.$" in projection:
            return {"entries": [copy.deepcopy(self.set_entry)]}
        if projection is not None and "entries.keyfacts" in projection:
            return {"entries": [{"keyfacts": self.set_entry.get("keyfacts")}]}
        return {"language": "en"}

    async def update_one(self, *_: object, **__: object) -> None:
        return None


def _patch_everywhere(monkeypatch: pytest.MonkeyPatch, name: str, replacement: object) -> None:
    """Replaces `name` in every app module that imported it, wherever the implementation put its import."""
    for module_name, module in list(sys.modules.items()):
        if module_name.startswith("app.") and hasattr(module, name):
            monkeypatch.setattr(module, name, replacement)


def _completed_entry(entry_id: str) -> dict:
    return {
        "entry_id": entry_id,
        "status": "completed",
        "ai_summary": f"AI summary of {entry_id}.",
        "ai_metrics": {"judges": []},
        "cross_metrics": None,
    }


@pytest.fixture
def stored_run(monkeypatch: pytest.MonkeyPatch) -> _FakeRunsCollection:
    # raising=False keeps a missing constant a red test instead of a setup error
    monkeypatch.setattr(mongo, "DATABASE_RETRY_INTERVAL_SECONDS", 0, raising=False)
    monkeypatch.setattr(mongo, "DATABASE_OUTAGE_WAIT_SECONDS", 0.05, raising=False)

    failed_entry = {"entry_id": "e3", "status": "failed", "ai_summary": None, "ai_metrics": None}
    runs = _FakeRunsCollection(
        {
            "_id": ObjectId(_RUN_ID),
            "evaluation_set_id": _SET_ID,
            "aggregate_metrics": {"entry_count": 3},
            "entries": [_completed_entry("e1"), _completed_entry("e2"), failed_entry],
        }
    )
    set_entry = {
        "entry_id": "any",
        "input_text": "Source text.",
        "golden_summary": None,
        "keyfacts": {"keyfacts": ["A fact."], "model": KEYFACT_MODEL.model_id()},
    }

    async def judge_summary(*_: object) -> SummaryJudgement:
        return SummaryJudgement(judge_model=_JUDGE_MODEL)

    async def find_set_entry(_set_id: str, entry_id: str) -> dict:
        return {**set_entry, "entry_id": entry_id}

    _patch_everywhere(monkeypatch, "get_evaluation_runs_collection", lambda: runs)
    _patch_everywhere(
        monkeypatch, "get_evaluation_sets_collection", lambda: _FakeSetsCollection(set_entry)
    )
    _patch_everywhere(monkeypatch, "judge_summary", judge_summary)
    _patch_everywhere(monkeypatch, "find_evaluation_set_entry_or_raise", find_set_entry)
    return runs


def _pass_status(runs: _FakeRunsCollection) -> dict:
    return runs.document["aggregate_metrics"]["judges"]


def _is_entry_result_write(update: dict) -> bool:
    return "$push" in update


@pytest.mark.parametrize(
    "write_that_drops_out",
    [
        pytest.param(
            lambda update: update["$set"].get("aggregate_metrics.judges.status") == "running",
            id="pass-running",
        ),
        pytest.param(_is_entry_result_write, id="entry-result"),
        pytest.param(
            lambda update: update["$set"].get("aggregate_metrics.judges.status") == "completed",
            id="final-status",
        ),
    ],
)
async def test_a_judge_pass_completes_when_one_database_write_drops_out_once(
    stored_run: _FakeRunsCollection, write_that_drops_out: Callable[[dict], bool]
) -> None:
    stored_run.drop_out_on_write_where(write_that_drops_out, times=1)

    await evaluation_run_metrics.run_judge_pass(_RUN_ID, _JUDGE_MODEL)

    assert stored_run.outage_writes_left == 0
    assert _pass_status(stored_run)["status"] == "completed"
    judged = {
        entry["entry_id"]: [j["judge_model"] for j in entry["ai_metrics"]["judges"]]
        for entry in stored_run.document["entries"]
        if entry["status"] == "completed"
    }
    assert judged == {"e1": [_JUDGE_MODEL], "e2": [_JUDGE_MODEL]}


async def test_a_judge_pass_ends_failed_when_the_database_stays_down_during_an_entry(
    stored_run: _FakeRunsCollection,
) -> None:
    stored_run.drop_out_on_write_where(_is_entry_result_write, times=10**9)

    with suppress(AutoReconnect):
        await evaluation_run_metrics.run_judge_pass(_RUN_ID, _JUDGE_MODEL)

    assert _pass_status(stored_run)["status"] == "failed"


async def test_an_entry_write_is_retried_through_the_outage_window_before_the_pass_gives_up(
    stored_run: _FakeRunsCollection,
) -> None:
    stored_run.drop_out_on_write_where(_is_entry_result_write, times=10**9)

    with suppress(AutoReconnect):
        await evaluation_run_metrics.run_judge_pass(_RUN_ID, _JUDGE_MODEL)

    assert stored_run.outage_attempts > 1

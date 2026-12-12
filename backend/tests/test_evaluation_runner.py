import asyncio
import copy
import time
from collections.abc import Callable
from unittest.mock import AsyncMock

import pytest
from bson import ObjectId
from pymongo.errors import AutoReconnect, NetworkTimeout

from app.core import mongo
from app.schemas.context_expansion import ContextExpansionResult
from app.schemas.evaluation_run_api import EvaluationRunCreateRequest
from app.schemas.summary import LlmSummaryResult, UsageMetadata
from app.schemas.summary_spec import SummarySpec
from app.services import evaluation_runner
from app.services.evaluation_runner import summarize_entry_statuses


def test_all_completed_is_a_completed_run() -> None:
    assert summarize_entry_statuses(["completed", "completed"]) == ("completed", 2, 2, 0)


def test_a_single_failure_does_not_fail_the_run() -> None:
    run_status, entry_count, completed, failed = summarize_entry_statuses(
        ["completed", "failed", "completed"]
    )
    assert run_status == "completed"
    assert (entry_count, completed, failed) == (3, 2, 1)


def test_a_run_where_nothing_succeeded_is_failed() -> None:
    assert summarize_entry_statuses(["failed", "failed"]) == ("failed", 2, 0, 2)


def test_counts_cover_every_entry_including_a_resumed_run() -> None:
    # The whole point of counting from the document: after a resume the loop only touched the
    # entries that were still outstanding, so a per-invocation count would report 1 of 1.
    _, entry_count, completed, _ = summarize_entry_statuses(["completed", "completed", "completed"])
    assert (entry_count, completed) == (3, 3)


_SOURCE_ENTRY = {"input_text": "word " * 500, "title": "T", "url": "https://example.com/a"}
_GOLDEN = "One sentence here. And a second one."


def _llm_result(summary: str) -> LlmSummaryResult:
    return LlmSummaryResult(
        summary=summary,
        source_url="https://example.com/a",
        usage=UsageMetadata(),
        raw_metadata={},
        raw_output="",
        input_text="",
        prompt_template=[],
        prompt_params={},
    )


@pytest.fixture
def mocked_entry_pipeline(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    mocks = {
        "find_evaluation_set_entry_or_raise": AsyncMock(return_value=_SOURCE_ENTRY),
        "generate_summary": AsyncMock(return_value=_llm_result("AI summary.")),
        "compute_statistical_metrics": AsyncMock(return_value={}),
        "compute_cross_metrics": AsyncMock(return_value={}),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(evaluation_runner, name, mock)
    return mocks


def _run_doc(spec: SummarySpec) -> dict:
    return {
        "_id": "run",
        "evaluation_set_id": "set",
        "model_name": "m",
        "model_provider": "p",
        "language": "en",
        "processing_strategy": "extract_then_synthesize",
        "context_expansion_mode": "none",
        "summary_spec": spec.model_dump(),
    }


def test_a_new_run_matches_the_reference_length_by_default() -> None:
    request = EvaluationRunCreateRequest(model_provider="p", model_name="m")
    assert request.summary_spec.length.policy == "match_reference"


@pytest.mark.parametrize(
    ("length", "expected"),
    [
        pytest.param({"policy": "match_reference"}, (7, 2), id="match-reference"),
        pytest.param({"policy": "explicit", "target_words": 40}, (40, 2), id="explicit"),
        pytest.param({"policy": "scaled_to_input", "slider": 0.0}, (17, 1), id="scaled"),
    ],
)
async def test_each_length_policy_reaches_the_model_as_a_resolved_length(
    mocked_entry_pipeline: dict[str, AsyncMock], length: dict, expected: tuple[int, int]
) -> None:
    spec = SummarySpec.model_validate({"length": length})

    result = await evaluation_runner._summarize_one_entry(
        _run_doc(spec), {"entry_id": "e", "golden_summary": _GOLDEN}, "en"
    )

    passed_length = mocked_entry_pipeline["generate_summary"].call_args.args[0].length
    assert (passed_length.target_words, passed_length.target_sentences) == expected
    assert result["resolved_length"] == {
        "target_words": expected[0],
        "target_sentences": expected[1],
    }
    assert mocked_entry_pipeline["generate_summary"].call_args.kwargs["strategy"] == (
        "extract_then_synthesize"
    )


async def test_a_markdown_bullet_list_is_stored_and_judged_as_the_summary_itself(
    mocked_entry_pipeline: dict[str, AsyncMock],
) -> None:
    mocked_entry_pipeline["generate_summary"].return_value = _llm_result("- a\n- b")
    spec = SummarySpec.model_validate(
        {"output_format": "bullets", "length": {"policy": "explicit", "target_words": 30}}
    )

    result = await evaluation_runner._summarize_one_entry(
        _run_doc(spec), {"entry_id": "e", "golden_summary": _GOLDEN}, "en"
    )

    assert result["status"] == "completed"
    assert result["ai_summary"] == "- a\n- b"
    cross_kwargs = mocked_entry_pipeline["compute_cross_metrics"].call_args.kwargs
    assert cross_kwargs["summary_text"] == "- a\n- b"
    assert cross_kwargs["language"] == "en"


async def test_case_26b_an_entry_without_golden_summary_skips_reference_metrics(
    mocked_entry_pipeline: dict[str, AsyncMock],
) -> None:
    spec = SummarySpec.model_validate({"length": {"policy": "explicit", "target_words": 40}})
    run_doc = {**_run_doc(spec), "processing_strategy": "direct"}

    result = await evaluation_runner._summarize_one_entry(
        run_doc, {"entry_id": "e", "golden_summary": None}, "en"
    )

    assert result["status"] == "completed"
    assert result["cross_metrics"] is None
    mocked_entry_pipeline["compute_cross_metrics"].assert_not_awaited()
    mocked_entry_pipeline["compute_statistical_metrics"].assert_awaited_once()


async def test_case_27_a_staged_run_stores_the_context_on_each_entry(
    mocked_entry_pipeline: dict[str, AsyncMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    expansion = ContextExpansionResult(
        mode="staged",
        channels=[],
        candidate_count=0,
        selected=[],
        usage=UsageMetadata(),
        duration_ms=5,
    )
    monkeypatch.setattr(
        evaluation_runner, "expand_context", AsyncMock(return_value=expansion), raising=False
    )
    spec = SummarySpec.model_validate({"length": {"policy": "explicit", "target_words": 40}})
    run_doc = {
        **_run_doc(spec),
        "processing_strategy": "direct",
        "context_expansion_mode": "staged",
    }

    result = await evaluation_runner._summarize_one_entry(
        run_doc, {"entry_id": "e", "golden_summary": _GOLDEN}, "en"
    )

    assert result["context_expansion"] == expansion.model_dump()


# ---------------------------------------------------------------- the database drops out for a moment

_OUTAGE_WINDOW_SECONDS = 0.05


@pytest.fixture
def short_outage_window(monkeypatch: pytest.MonkeyPatch) -> None:
    # raising=False keeps a missing constant a red test instead of a setup error
    monkeypatch.setattr(mongo, "DATABASE_RETRY_INTERVAL_SECONDS", 0, raising=False)
    monkeypatch.setattr(
        mongo, "DATABASE_OUTAGE_WAIT_SECONDS", _OUTAGE_WINDOW_SECONDS, raising=False
    )


async def test_an_operation_is_retried_after_the_database_drops_out(
    short_outage_window: None,
) -> None:
    attempts = 0

    async def operation() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise AutoReconnect("primary unreachable")
        return "stored"

    assert await mongo.retry_while_database_unreachable(operation) == "stored"
    assert attempts == 2


async def test_a_network_timeout_counts_as_the_database_being_unreachable(
    short_outage_window: None,
) -> None:
    attempts = 0

    async def operation() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise NetworkTimeout("socket timed out")
        return "stored"

    assert await mongo.retry_while_database_unreachable(operation) == "stored"
    assert attempts == 2


async def test_the_last_error_is_raised_once_the_outage_window_has_elapsed(
    short_outage_window: None,
) -> None:
    raised: list[AutoReconnect] = []

    async def operation() -> None:
        raised.append(AutoReconnect(f"attempt {len(raised) + 1}"))
        raise raised[-1]

    started_at = time.monotonic()
    with pytest.raises(AutoReconnect) as excinfo:
        await asyncio.wait_for(mongo.retry_while_database_unreachable(operation), timeout=5)

    assert time.monotonic() - started_at >= _OUTAGE_WINDOW_SECONDS
    assert len(raised) > 1
    assert excinfo.value is raised[-1]


async def test_any_other_error_propagates_without_a_retry(short_outage_window: None) -> None:
    attempts = 0

    async def operation() -> None:
        nonlocal attempts
        attempts += 1
        raise ValueError("bad query")

    with pytest.raises(ValueError, match="bad query"):
        await mongo.retry_while_database_unreachable(operation)
    assert attempts == 1


class _FakeRunsCollection:
    """The run document in memory; a write can be made to fail with AutoReconnect, once, at the edge."""

    def __init__(self, document: dict) -> None:
        self.document = document
        self.outage_hits: Callable[[dict], bool] | None = None
        self.outages_raised = 0

    def drop_out_once_on_write_where(self, hits: Callable[[dict], bool]) -> None:
        self.outage_hits = hits

    async def find_one(self, _query: dict, _projection: dict | None = None) -> dict:
        return copy.deepcopy(self.document)

    async def update_one(self, query: dict, update: dict, **_: object) -> None:
        fields = update["$set"]
        if self.outage_hits is not None and self.outage_hits(fields):
            self.outage_hits = None
            self.outages_raised += 1
            raise AutoReconnect("primary unreachable")
        entry = next(
            (e for e in self.document["entries"] if e["entry_id"] == query.get("entries.entry_id")),
            None,
        )
        for path, value in fields.items():
            if path.startswith("entries.$."):
                entry[path.removeprefix("entries.$.")] = value
                continue
            *parents, leaf = path.split(".")
            container = self.document
            for parent in parents:
                container = container.setdefault(parent, {})
            container[leaf] = value


class _FakeSetsCollection:
    async def find_one(self, _query: dict, _projection: dict | None = None) -> dict:
        return {"language": "en"}


@pytest.fixture
def stored_run(monkeypatch: pytest.MonkeyPatch, short_outage_window: None) -> _FakeRunsCollection:
    spec = SummarySpec.model_validate({"length": {"policy": "explicit", "target_words": 40}})
    document = {
        **_run_doc(spec),
        "_id": ObjectId(),
        "evaluation_set_id": str(ObjectId()),
        "rate_limit_delay_ms": 0,
        "status": "pending",
        "entries": [
            {"entry_id": entry_id, "golden_summary": _GOLDEN, "status": "pending"}
            for entry_id in ("e1", "e2")
        ],
    }
    runs = _FakeRunsCollection(document)
    monkeypatch.setattr(evaluation_runner, "get_evaluation_runs_collection", lambda: runs)
    monkeypatch.setattr(
        evaluation_runner, "get_evaluation_sets_collection", lambda: _FakeSetsCollection()
    )
    return runs


@pytest.mark.parametrize(
    "write_that_drops_out",
    [
        pytest.param(
            lambda fields: fields.get("entries.$.status") == "running", id="entry-running"
        ),
        pytest.param(
            lambda fields: fields.get("entries.$.status") == "completed", id="entry-result"
        ),
        pytest.param(lambda fields: "aggregate_metrics.completed_entries" in fields, id="finalize"),
    ],
)
async def test_a_run_completes_when_one_database_write_drops_out_once(
    mocked_entry_pipeline: dict[str, AsyncMock],
    stored_run: _FakeRunsCollection,
    write_that_drops_out: Callable[[dict], bool],
) -> None:
    stored_run.drop_out_once_on_write_where(write_that_drops_out)

    await evaluation_runner.run_evaluation_batch(str(stored_run.document["_id"]))

    assert stored_run.outages_raised == 1
    assert stored_run.document["status"] == "completed"
    assert [entry["status"] for entry in stored_run.document["entries"]] == ["completed"] * 2
    assert [entry["ai_summary"] for entry in stored_run.document["entries"]] == ["AI summary."] * 2
    assert stored_run.document["aggregate_metrics"]["completed_entries"] == 2


async def test_an_entry_whose_result_was_produced_is_not_summarised_again_after_a_dropout(
    mocked_entry_pipeline: dict[str, AsyncMock], stored_run: _FakeRunsCollection
) -> None:
    stored_run.drop_out_once_on_write_where(
        lambda fields: fields.get("entries.$.status") == "completed"
    )

    await evaluation_runner.run_evaluation_batch(str(stored_run.document["_id"]))

    assert stored_run.outages_raised == 1
    assert mocked_entry_pipeline["generate_summary"].await_count == 2

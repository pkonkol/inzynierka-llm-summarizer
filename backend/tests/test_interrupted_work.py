from unittest.mock import AsyncMock, MagicMock

import pytest
from bson import ObjectId

from app.core.config import settings
from app.services import interrupted_work
from app.services.metrics.fact_level_judges import KEYFACT_MODEL

KEYFACT_MODEL_ID = "openrouter:keyfact-extractor"


def _empty_cursor() -> MagicMock:
    cursor = MagicMock()
    cursor.__aiter__.return_value = iter(())
    return cursor


@pytest.fixture
def runs_collection(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    collection = AsyncMock()
    collection.find = MagicMock(return_value=_empty_cursor())
    monkeypatch.setattr(interrupted_work, "get_evaluation_runs_collection", lambda: collection)
    return collection


@pytest.fixture
def jobs_collection(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    collection = AsyncMock()
    collection.find = MagicMock(return_value=_empty_cursor())
    monkeypatch.setattr(interrupted_work, "get_jobs_collection", lambda: collection)
    return collection


@pytest.fixture
def sets_collection(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    collection = AsyncMock()
    collection.find = MagicMock(return_value=_empty_cursor())
    monkeypatch.setattr(interrupted_work, "get_evaluation_sets_collection", lambda: collection)
    return collection


async def _claim_judge_pass(keyfact_model: str = KEYFACT_MODEL_ID) -> bool:
    return await interrupted_work.claim_judge_pass_for_queue(
        ObjectId(),
        "openrouter:judge",
        calibrated_judges_only=False,
        keyfact_model=keyfact_model,
    )


async def test_claim_succeeds_only_when_the_conditional_update_matched(
    runs_collection: AsyncMock,
) -> None:
    runs_collection.update_one.return_value.modified_count = 1
    assert await interrupted_work.claim_evaluation_run_for_resume(ObjectId()) is True

    runs_collection.update_one.return_value.modified_count = 0
    assert await interrupted_work.claim_evaluation_run_for_resume(ObjectId()) is False


async def test_claim_requires_a_stale_heartbeat_and_spends_an_attempt(
    runs_collection: AsyncMock,
) -> None:
    runs_collection.update_one.return_value.modified_count = 1
    await interrupted_work.claim_evaluation_run_for_resume(ObjectId())

    query, update = runs_collection.update_one.call_args.args
    assert "heartbeat_at" in query
    assert query["resume_attempts"] == {"$lt": settings.max_resume_attempts}
    assert update["$inc"] == {"resume_attempts": 1}


async def test_a_manual_resume_lifts_the_cap_but_keeps_the_heartbeat_check(
    runs_collection: AsyncMock,
) -> None:
    runs_collection.update_one.return_value.modified_count = 1
    await interrupted_work.claim_evaluation_run_for_resume(ObjectId(), reset_attempts=True)

    query, update = runs_collection.update_one.call_args.args
    # Skipping this is how two loops end up writing the same entries.
    assert "heartbeat_at" in query
    assert "resume_attempts" not in query
    assert update["$set"]["resume_attempts"] == 0
    assert "$inc" not in update


async def test_startup_does_not_wait_out_a_staleness_window(
    runs_collection: AsyncMock, jobs_collection: AsyncMock, sets_collection: AsyncMock
) -> None:
    await interrupted_work._resume_resumable_work()

    run_query = runs_collection.find.call_args_list[0].args[0]
    # A run killed a minute before the restart has a fresh heartbeat; requiring staleness here
    # would leave it unresumed until some later boot.
    assert "heartbeat_at" not in run_query
    assert run_query["resume_attempts"] == {"$lt": settings.max_resume_attempts}


async def test_golden_metrics_passes_are_resumed_by_attempt_budget_not_heartbeat(
    runs_collection: AsyncMock, jobs_collection: AsyncMock, sets_collection: AsyncMock
) -> None:
    await interrupted_work._resume_resumable_work()

    set_query = sets_collection.find.call_args.args[0]
    assert set_query["golden_metrics_pass.status"] == {"$in": ["pending", "running"]}
    assert set_query["golden_metrics_pass.resume_attempts"] == {"$lt": settings.max_resume_attempts}


async def test_golden_metrics_queue_claim_succeeds_only_when_the_update_matched(
    sets_collection: AsyncMock,
) -> None:
    sets_collection.update_one.return_value.modified_count = 1
    assert await interrupted_work.claim_golden_metrics_pass_for_queue(ObjectId()) is True

    sets_collection.update_one.return_value.modified_count = 0
    assert await interrupted_work.claim_golden_metrics_pass_for_queue(ObjectId()) is False


async def test_golden_metrics_queue_claim_allows_missing_failed_or_stale(
    sets_collection: AsyncMock,
) -> None:
    sets_collection.update_one.return_value.modified_count = 1
    await interrupted_work.claim_golden_metrics_pass_for_queue(ObjectId())

    query, update = sets_collection.update_one.call_args.args
    conditions = query["$or"]
    assert {"golden_metrics_pass": None} in conditions
    assert {"golden_metrics_pass.status": "failed"} in conditions
    assert any(
        cond.get("golden_metrics_pass.status") == {"$in": ["pending", "running"]}
        and "golden_metrics_pass.heartbeat_at" in cond
        for cond in conditions
    )
    assert update["$set"]["golden_metrics_pass.status"] == "pending"
    assert update["$set"]["golden_metrics_pass.resume_attempts"] == 0
    assert update["$set"]["golden_metrics_pass.error"] is None


async def test_judge_claim_requires_a_finished_run_and_resets_the_pass(
    runs_collection: AsyncMock,
) -> None:
    runs_collection.update_one.return_value.modified_count = 1
    assert await _claim_judge_pass() is True

    query, update = runs_collection.update_one.call_args.args
    assert query["status"] == {"$nin": ["pending", "running"]}
    conditions = query["$or"]
    assert {"aggregate_metrics.judges": None} in conditions
    assert {"aggregate_metrics.judges.status": {"$in": ["completed", "failed"]}} in conditions
    # A pass with a fresh heartbeat is still owned by a live loop; taking it is how two passes pay the judge twice.
    assert any("aggregate_metrics.judges.heartbeat_at" in cond for cond in conditions)
    new_pass = update["$set"]["aggregate_metrics.judges"]
    assert new_pass["status"] == "pending"
    assert new_pass["resume_attempts"] == 0

    runs_collection.update_one.return_value.modified_count = 0
    assert await _claim_judge_pass() is False


async def test_claim_judge_pass_records_provenance(
    runs_collection: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "git_sha", "abc1234")
    monkeypatch.setattr(settings, "llm_temperature", 1.0)
    runs_collection.update_one.return_value.modified_count = 1

    await _claim_judge_pass()

    new_pass = runs_collection.update_one.call_args.args[1]["$set"]["aggregate_metrics.judges"]
    assert (new_pass["git_sha"], new_pass["temperature"], new_pass["judge_model"]) == (
        "abc1234",
        1.0,
        "openrouter:judge",
    )


async def test_claim_judge_pass_records_the_keyfact_model(runs_collection: AsyncMock) -> None:
    runs_collection.update_one.return_value.modified_count = 1

    await _claim_judge_pass(keyfact_model=KEYFACT_MODEL_ID)

    new_pass = runs_collection.update_one.call_args.args[1]["$set"]["aggregate_metrics.judges"]
    assert new_pass["keyfact_model"] == KEYFACT_MODEL_ID


def test_judge_pass_provenance_records_the_keyfact_model() -> None:
    provenance = interrupted_work.judge_pass_provenance(
        "openrouter:judge", calibrated_judges_only=False, keyfact_model=KEYFACT_MODEL_ID
    )

    assert provenance["keyfact_model"] == KEYFACT_MODEL_ID


async def test_judge_passes_are_resumed_by_attempt_budget_not_heartbeat(
    runs_collection: AsyncMock, jobs_collection: AsyncMock, sets_collection: AsyncMock
) -> None:
    await interrupted_work._resume_resumable_work()

    judge_query = runs_collection.find.call_args_list[-1].args[0]
    assert judge_query["aggregate_metrics.judges.status"] == {"$in": ["pending", "running"]}
    assert judge_query["aggregate_metrics.judges.resume_attempts"] == {
        "$lt": settings.max_resume_attempts
    }
    assert "aggregate_metrics.judges.heartbeat_at" not in judge_query


async def _resume_stored_judge_pass(
    runs_collection: AsyncMock, monkeypatch: pytest.MonkeyPatch, stored_pass: dict
) -> list[tuple[str, str, bool, str]]:
    """What the restart loop hands to run_judge_pass: (run id, judge, calibrated flag, keyfact model)."""
    run_id = ObjectId()
    one_pass = MagicMock()
    one_pass.__aiter__.return_value = iter(
        [{"_id": run_id, "aggregate_metrics": {"judges": stored_pass}}]
    )
    runs_collection.find = MagicMock(side_effect=[_empty_cursor(), one_pass])
    resumed: list[tuple[str, str, bool, str]] = []

    def fake_pass(
        resumed_run_id: str,
        judge_model: str,
        calibrated_judges_only: bool,
        keyfact_model: str = "not passed",
    ) -> str:
        resumed.append((resumed_run_id, judge_model, calibrated_judges_only, keyfact_model))
        return "judge pass"

    monkeypatch.setattr(interrupted_work, "run_judge_pass", fake_pass)
    monkeypatch.setattr(interrupted_work, "spawn_tracked_task", lambda work, kind: None)

    await interrupted_work._resume_resumable_work()

    assert [call[0] for call in resumed] == [str(run_id)]
    return resumed


async def test_a_resumed_judge_pass_keeps_the_judge_it_was_claimed_with(
    runs_collection: AsyncMock,
    jobs_collection: AsyncMock,
    sets_collection: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored_pass = {
        "status": "running",
        "judge_model": "openrouter:second",
        "calibrated_judges_only": True,
    }

    [
        (_run_id, judge_model, calibrated_judges_only, _keyfact_model)
    ] = await _resume_stored_judge_pass(runs_collection, monkeypatch, stored_pass)

    assert (judge_model, calibrated_judges_only) == ("openrouter:second", True)


async def test_a_resumed_judge_pass_keeps_the_keyfact_model_it_was_claimed_with(
    runs_collection: AsyncMock,
    jobs_collection: AsyncMock,
    sets_collection: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored_pass = {
        "status": "running",
        "judge_model": "openrouter:second",
        "keyfact_model": KEYFACT_MODEL_ID,
    }

    [(_run_id, _judge_model, _calibrated, keyfact_model)] = await _resume_stored_judge_pass(
        runs_collection, monkeypatch, stored_pass
    )

    assert keyfact_model == KEYFACT_MODEL_ID


async def test_a_resumed_judge_pass_stored_without_keyfact_model_resumes_with_the_default_one(
    runs_collection: AsyncMock,
    jobs_collection: AsyncMock,
    sets_collection: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored_pass = {"status": "running", "judge_model": "openrouter:second"}

    [(_run_id, _judge_model, _calibrated, keyfact_model)] = await _resume_stored_judge_pass(
        runs_collection, monkeypatch, stored_pass
    )

    assert keyfact_model == KEYFACT_MODEL.model_id()


async def test_runs_expire_on_the_heartbeat_rather_than_creation_time(
    runs_collection: AsyncMock,
) -> None:
    await interrupted_work.cleanup_stale_evaluation_runs()

    query, _ = runs_collection.update_many.call_args_list[0].args
    assert "heartbeat_at" in query
    # Keying off created_at is what killed long live runs after two hours.
    assert "created_at" not in query


async def test_stale_jobs_are_counted(jobs_collection: AsyncMock) -> None:
    jobs_collection.update_many.return_value.modified_count = 2
    assert await interrupted_work.cleanup_stale_pending_jobs() == 2


async def test_judge_passes_expire_on_their_own_heartbeat(runs_collection: AsyncMock) -> None:
    await interrupted_work.cleanup_stale_judge_passes()

    query, update = runs_collection.update_many.call_args.args
    assert "aggregate_metrics.judges.heartbeat_at" in query
    assert update["$set"]["aggregate_metrics.judges.status"] == "failed"


async def test_recovery_resumes_before_it_fails_stale_work(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def record(name: str) -> AsyncMock:
        return AsyncMock(side_effect=lambda: calls.append(name) or 0)

    cleanups = [
        "cleanup_stale_pending_jobs",
        "cleanup_stale_evaluation_runs",
        "cleanup_stale_golden_metrics_passes",
        "cleanup_stale_judge_passes",
        "cleanup_stale_fact_checks",
    ]
    for name in ["_resume_resumable_work", *cleanups]:
        monkeypatch.setattr(interrupted_work, name, record(name))

    await interrupted_work.recover_interrupted_work()

    # Cleaning first would mark every resumable document failed before resume could see it.
    assert calls == ["_resume_resumable_work", *cleanups]


async def test_case_18_19_20_only_unfinished_fact_checks_of_completed_jobs_fail(
    jobs_collection: AsyncMock,
) -> None:
    jobs_collection.update_many.return_value.modified_count = 1

    assert await interrupted_work.cleanup_stale_fact_checks() == 1

    query, update = jobs_collection.update_many.call_args.args
    # cs19: a job still summarizing is resumed before cleanup and will start its own fact check.
    # rv4: a job that failed while summarizing must not keep a pending fact check.
    assert query["status"] == {"$in": ["completed", "failed"]}
    # rv1: a fresh fact check may run on another instance that is still alive.
    assert "updated_at" in query
    # cs20: completed fact checks and jobs without one stay as they are.
    assert query["fact_check.status"] == {"$in": ["pending", "running"]}
    assert update["$set"]["fact_check.status"] == "failed"
    assert update["$set"]["fact_check.error"]

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import structlog
from bson import ObjectId
from pymongo.asynchronous.collection import AsyncCollection

from ..core.background_work import track_background_work
from ..core.mongo import (
    find_evaluation_set_entry_or_raise,
    get_evaluation_runs_collection,
    get_evaluation_sets_collection,
    retry_while_database_unreachable,
)
from ..schemas.summary import LlmSummaryRequest
from ..schemas.summary_spec import SummarySpec, resolve_target_length
from ..services.metrics import (
    compute_cross_metrics,
    compute_statistical_metrics,
)
from .context_expansion import expand_context
from .llm import generate_summary

log = structlog.get_logger(__name__)

_TERMINAL_ENTRY_STATUSES = frozenset({"completed", "failed"})


def summarize_entry_statuses(entry_statuses: list[str]) -> tuple[str, int, int, int]:
    """-> (run_status, entry_count, completed_entries, failed_entries).

    A run is complete once every entry reached a terminal state, whatever the mix: individual
    failures are reported through failed_entries rather than by discarding the whole run. It is
    failed only when nothing came out of it at all.
    """
    completed = sum(1 for status in entry_statuses if status == "completed")
    failed = sum(1 for status in entry_statuses if status == "failed")
    run_status = "completed" if completed > 0 else "failed"
    return run_status, len(entry_statuses), completed, failed


async def _mark_run_failed(runs: AsyncCollection, run_id: str, error: str) -> None:
    await runs.update_one(
        {"_id": ObjectId(run_id)},
        {
            "$set": {
                "status": "failed",
                "finished_at": datetime.now(UTC),
                "aggregate_metrics.error": error,
            }
        },
    )


async def _reference_metrics(
    golden_summary: str | None, summary_text: str, language: str
) -> dict[str, float | None] | None:
    """An entry imported without a reference summary has nothing to compare against."""
    if golden_summary is None:
        return None
    return await compute_cross_metrics(
        reference_text=golden_summary, summary_text=summary_text, language=language
    )


async def _summarize_one_entry(run_doc: dict, run_entry: dict, set_language: str) -> dict:
    """Everything written back about a single entry, including the failure case."""
    entry_id = run_entry["entry_id"]
    try:
        source_entry = await retry_while_database_unreachable(
            find_evaluation_set_entry_or_raise, run_doc["evaluation_set_id"], entry_id
        )
        spec = SummarySpec.model_validate(run_doc["summary_spec"])
        length = resolve_target_length(
            spec.length,
            input_words=len(source_entry["input_text"].split()),
            golden_summary=run_entry["golden_summary"],
        )
        context_expansion = await expand_context(
            source_entry["input_text"],
            source_entry["url"],
            run_doc["context_expansion_mode"],
            run_doc["model_provider"],
            run_doc["model_name"],
        )
        summary = await generate_summary(
            LlmSummaryRequest(
                text=source_entry["input_text"],
                source_url=source_entry["url"],
                model_name=run_doc["model_name"],
                model_provider=run_doc["model_provider"],
                language=run_doc["language"],
                spec=spec,
                length=length,
                related_sources=context_expansion.selected,
            ),
            strategy=run_doc["processing_strategy"],
        )
        ai_metrics, cross_metrics = await asyncio.gather(
            compute_statistical_metrics(
                summary_text=summary.summary,
                source_text=source_entry["input_text"],
            ),
            _reference_metrics(run_entry["golden_summary"], summary.summary, set_language),
        )
    except Exception as exc:
        log.exception("evaluation entry failed", entry_id=entry_id, run_id=str(run_doc["_id"]))
        return {"status": "failed", "error": str(exc)}

    return {
        "status": "completed",
        "error": None,
        "ai_summary": summary.summary,
        "context_expansion": context_expansion.model_dump(),
        "resolved_length": length.model_dump(),
        "ai_metrics": ai_metrics,
        "cross_metrics": cross_metrics,
    }


async def _finalize_run(runs: AsyncCollection, run_id: str) -> None:
    """Counts from the stored document, because a resumed loop only touched what was left."""
    final_doc = await runs.find_one({"_id": ObjectId(run_id)}, {"entries.status": 1})
    if final_doc is None:
        # Reachable: DELETE /runs/{run_id} can land while the loop is still working.
        log.info("evaluation run deleted while running", run_id=run_id)
        return

    entry_statuses = [entry["status"] for entry in final_doc["entries"]]
    if any(status not in _TERMINAL_ENTRY_STATUSES for status in entry_statuses):
        log.warning("evaluation run ended with entries unfinished", run_id=run_id)
        return

    run_status, entry_count, completed, failed = summarize_entry_statuses(entry_statuses)
    await runs.update_one(
        {"_id": ObjectId(run_id)},
        # Dotted keys, so finishing a run does not wipe aggregate_metrics.judges written by a
        # judge pass that already ran.
        {
            "$set": {
                "status": run_status,
                "finished_at": datetime.now(UTC),
                "aggregate_metrics.entry_count": entry_count,
                "aggregate_metrics.completed_entries": completed,
                "aggregate_metrics.failed_entries": failed,
            }
        },
    )
    log.info(
        "evaluation run finished",
        run_id=run_id,
        status=run_status,
        completed_entries=completed,
        failed_entries=failed,
    )


async def _mark_entry_running(runs: AsyncCollection, entry_filter: dict[str, Any]) -> None:
    await runs.update_one(
        entry_filter,
        {"$set": {"entries.$.status": "running", "heartbeat_at": datetime.now(UTC)}},
    )


async def _store_entry_result(
    runs: AsyncCollection, entry_filter: dict[str, Any], result: dict[str, Any]
) -> None:
    write = {f"entries.$.{key}": value for key, value in result.items()}
    write["heartbeat_at"] = datetime.now(UTC)
    if result["status"] == "completed":
        # Progress earns the attempt budget back, so the cap counts attempts that achieved
        # nothing rather than reclamations of a run that was working the whole time.
        write["resume_attempts"] = 0
    await runs.update_one(entry_filter, {"$set": write})


@track_background_work("evaluation_run")
async def run_evaluation_batch(run_id: str) -> None:
    runs = get_evaluation_runs_collection()
    sets = get_evaluation_sets_collection()

    run_doc = await runs.find_one(
        {"_id": ObjectId(run_id)},
        {
            "evaluation_set_id": 1,
            "model_name": 1,
            "model_provider": 1,
            "language": 1,
            "processing_strategy": 1,
            "summary_spec": 1,
            "rate_limit_delay_ms": 1,
            "context_expansion_mode": 1,
            "entries.entry_id": 1,
            "entries.golden_summary": 1,
            "entries.status": 1,
        },
    )
    if run_doc is None:
        return

    set_doc = await sets.find_one({"_id": ObjectId(run_doc["evaluation_set_id"])}, {"language": 1})
    if set_doc is None:
        await _mark_run_failed(runs, run_id, "Evaluation set not found")
        return

    await runs.update_one(
        {"_id": ObjectId(run_id)},
        {"$set": {"status": "running", "finished_at": None, "heartbeat_at": datetime.now(UTC)}},
    )

    remaining = [e for e in run_doc["entries"] if e["status"] not in _TERMINAL_ENTRY_STATUSES]
    log.info(
        "evaluation run starting",
        run_id=run_id,
        remaining_entries=len(remaining),
        total_entries=len(run_doc["entries"]),
    )

    for run_entry in remaining:
        entry_id = run_entry["entry_id"]
        entry_filter = {"_id": ObjectId(run_id), "entries.entry_id": entry_id}

        await retry_while_database_unreachable(_mark_entry_running, runs, entry_filter)
        result = await _summarize_one_entry(run_doc, run_entry, set_doc["language"])
        await retry_while_database_unreachable(_store_entry_result, runs, entry_filter, result)

        if run_doc["rate_limit_delay_ms"] > 0:
            await asyncio.sleep(run_doc["rate_limit_delay_ms"] / 1000)

    await retry_while_database_unreachable(_finalize_run, runs, run_id)

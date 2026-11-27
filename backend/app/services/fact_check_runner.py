# services/fact_check_runner.py — the fact check a visitor starts under a completed summary

import asyncio
from datetime import UTC, datetime
from typing import Any

import structlog
from pymongo.asynchronous.collection import AsyncCollection

from ..core.background_work import spawn_tracked_task, track_background_work
from ..core.config import settings
from ..core.mongo import get_jobs_collection
from ..schemas.context_expansion import ContextExpansionResult, RelatedSource
from ..schemas.fact_check import AssessedSource, ClaimSearch, FactCheck, LlmAssessmentRequest
from ..schemas.usage import UsageMetadata
from .context_expansion import expand_context, search_fact_checks
from .llm.assessment import generate_assessment

log = structlog.get_logger(__name__)

NO_SOURCES_TEXT = "Nie znaleziono źródeł do porównania."
FAILED_MESSAGE = "Nie udało się sprawdzić faktów. Spróbuj ponownie później."
UNAVAILABLE_MESSAGE = (
    "Sprawdzanie faktów jest teraz niedostępne: serwer nie ma skonfigurowanych wyszukiwarek. "
    "Samo podsumowanie działa."
)


class FactCheckNotAllowedError(RuntimeError):
    """The summary is not completed yet, or its fact check is already queued, running or done."""


class FactCheckUnavailableError(RuntimeError):
    """The server lacks an API key that every fact check searches with."""


def require_fact_check_search_keys() -> None:
    """Raises FactCheckUnavailableError naming the missing keys, before any quota is spent or job queued."""
    search_keys = {
        "EXA_API_KEY": settings.exa_api_key,
        "FACTCHECK_API_KEY": settings.factcheck_api_key,
        "OPENALEX_API_KEY": settings.openalex_api_key,
    }
    missing_keys = [name for name, key in search_keys.items() if key is None]
    if missing_keys:
        log.error("fact check unavailable: search api keys missing", missing_keys=missing_keys)
        raise FactCheckUnavailableError(f"missing {', '.join(missing_keys)}")


def pending_fact_check(requested_at: datetime) -> FactCheck:
    return FactCheck(
        status="pending",
        requested_at=requested_at,
        text=None,
        sources=[],
        context_expansion=None,
        claim_search=None,
        usage=None,
        duration_ms=None,
        error=None,
    )


async def start_fact_check(job_id: str) -> None:
    """Marks the job's fact check pending and runs it in the background; a failed one may be started again."""
    log.debug("starting fact check", job_id=job_id)
    requested_at = datetime.now(UTC)
    pending = pending_fact_check(requested_at)
    # One conditional write, so two clicks at once cannot both start a fact check.
    result = await get_jobs_collection().update_one(
        {
            "job_id": job_id,
            "status": "completed",
            "$or": [{"fact_check": None}, {"fact_check.status": "failed"}],
        },
        {"$set": {"fact_check": pending.model_dump(), "updated_at": requested_at}},
    )
    if result.modified_count == 0:
        raise FactCheckNotAllowedError(f"job {job_id} cannot start a fact check now")

    log.info("fact check requested", job_id=job_id)
    spawn_tracked_task(run_fact_check(job_id), kind="fact_check")


@track_background_work("fact_check")
async def run_fact_check(job_id: str) -> None:
    """Searches fact-checking sites and the web for the job's source, writes the assessment and stores it on the job."""
    jobs_collection = get_jobs_collection()
    job = await jobs_collection.find_one({"job_id": job_id})
    if job is None:
        raise ValueError(f"Job {job_id} not found")

    structlog.contextvars.bind_contextvars(job_id=job_id)
    started_at = datetime.now(UTC)
    try:
        await _set_fact_check_fields(jobs_collection, job_id, {"status": "running"})
        log.info("fact check started")
        fact_check = await _check_facts(job, started_at)
        # A fact check that startup cleanup already failed stays failed: clients stopped polling it.
        await jobs_collection.update_one(
            {"job_id": job_id, "fact_check.status": "running"},
            {"$set": {"fact_check": fact_check.model_dump(), "updated_at": datetime.now(UTC)}},
        )
        log.info(
            "fact check completed",
            source_count=len(fact_check.sources),
            duration_ms=fact_check.duration_ms,
        )
    except Exception as exc:
        log.exception("fact check failed", error_types=_leaf_error_types(exc))
        await _set_fact_check_fields(
            jobs_collection, job_id, {"status": "failed", "error": FAILED_MESSAGE}
        )
    finally:
        structlog.contextvars.unbind_contextvars("job_id")


def _leaf_error_types(error: BaseException) -> list[str]:
    """The TaskGroup in _search_sources wraps its failures in an ExceptionGroup."""
    if isinstance(error, BaseExceptionGroup):
        return [name for inner in error.exceptions for name in _leaf_error_types(inner)]
    return [type(error).__name__]


async def _check_facts(job: dict[str, Any], started_at: datetime) -> FactCheck:
    source_text = job["input_text"]  # the completed summary stored the full text its model read
    claim_search, fact_check_sources, context_expansion = await _search_sources(job, source_text)
    related_sources = _fact_checks_first(fact_check_sources, context_expansion.selected)
    text, assessed_sources, usage = await _assess(job, source_text, related_sources)
    return FactCheck(
        status="completed",
        requested_at=job["fact_check"]["requested_at"],
        text=text,
        sources=assessed_sources,
        context_expansion=context_expansion,
        claim_search=claim_search,
        usage=usage,
        duration_ms=int((datetime.now(UTC) - started_at).total_seconds() * 1000),
        error=None,
    )


async def _search_sources(
    job: dict[str, Any], source_text: str
) -> tuple[ClaimSearch, list[RelatedSource], ContextExpansionResult]:
    """Both searches at once; a failure in one cancels the other, which would otherwise keep paying for searches."""
    async with asyncio.TaskGroup() as searches:
        fact_check_search = searches.create_task(
            search_fact_checks(
                source_text, job["source_url"], job["model_provider"], job["model_name"]
            )
        )
        general_search = searches.create_task(_search_related_sources(job, source_text))
    claim_search, fact_check_sources = fact_check_search.result()
    return claim_search, fact_check_sources, general_search.result()


async def _assess(
    job: dict[str, Any], source_text: str, related_sources: list[RelatedSource]
) -> tuple[str, list[AssessedSource], UsageMetadata]:
    if not related_sources:
        return NO_SOURCES_TEXT, [], UsageMetadata()

    assessment = await generate_assessment(
        LlmAssessmentRequest(
            text=source_text,
            source_url=job["source_url"],
            language=job["language"],
            model_provider=job["model_provider"],
            model_name=job["model_name"],
            target_words=job["resolved_length"]["target_words"],
            related_sources=related_sources,
        )
    )
    assessed_sources = [
        AssessedSource(**source.model_dump(), stance=stance)
        for source, stance in zip(related_sources, assessment.source_stances, strict=True)
    ]
    return assessment.text, assessed_sources, assessment.usage


def _fact_checks_first(
    fact_check_sources: list[RelatedSource], general_sources: list[RelatedSource]
) -> list[RelatedSource]:
    fact_check_urls = {source.url for source in fact_check_sources}
    return fact_check_sources + [
        source for source in general_sources if source.url not in fact_check_urls
    ]


async def _search_related_sources(job: dict[str, Any], source_text: str) -> ContextExpansionResult:
    """The web context toggle already ran the same staged search for the summary; paying for it twice buys nothing."""
    if job["context_expansion_mode"] == "staged":
        return ContextExpansionResult.model_validate(job["context_expansion"])
    return await expand_context(
        source_text, job["source_url"], "staged", job["model_provider"], job["model_name"]
    )


async def _set_fact_check_fields(
    jobs_collection: AsyncCollection, job_id: str, fields: dict[str, Any]
) -> None:
    await jobs_collection.update_one(
        {"job_id": job_id},
        {
            "$set": {
                **{f"fact_check.{name}": value for name, value in fields.items()},
                "updated_at": datetime.now(UTC),
            }
        },
    )

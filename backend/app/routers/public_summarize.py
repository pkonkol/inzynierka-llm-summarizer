from typing import Annotated, Self

import structlog
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import Field, model_validator

from ..core.auth import is_logged_in
from ..core.config import settings
from ..core.mongo import get_jobs_collection
from ..core.rate_limit import enforce_public_rate_limit, enforce_public_web_search_limit
from ..schemas.job_api import JobCreatedResponse, SummarizeSourceRequest
from ..services.fact_check_runner import (
    UNAVAILABLE_MESSAGE,
    FactCheckNotAllowedError,
    FactCheckUnavailableError,
    require_fact_check_search_keys,
    start_fact_check,
)
from .summarize import queue_summarization_job

router = APIRouter(prefix="/api/v1/public", tags=["public"])
log = structlog.get_logger(__name__)

# Lifts the hourly limit and the daily search budget; the searches still count towards that budget.
LoggedIn = Annotated[bool, Depends(is_logged_in)]


class PublicSummarizeRequest(SummarizeSourceRequest):
    input_text: str | None = Field(
        default=None, min_length=1, max_length=settings.public_max_input_chars
    )
    language: str = "auto"
    check_facts: bool = False

    @model_validator(mode="after")
    def _reject_free_text_instructions(self) -> Self:
        # The visitor never sees this field, and free text from an anonymous caller lands
        # verbatim in the prompt.
        if self.summary_spec.extra_instructions is not None:
            raise ValueError("extra_instructions is not available on the public endpoint")
        return self

    @model_validator(mode="after")
    def _reject_context_section(self) -> Self:
        if self.summary_spec.context_section is not None:
            raise ValueError("context_section is only available in the admin console for now")
        return self

    @model_validator(mode="after")
    def _require_supported_language(self) -> Self:
        # The value is interpolated into the prompt, so it must be one we chose.
        if self.language not in settings.supported_summary_languages:
            raise ValueError(f"language must be one of {settings.supported_summary_languages}")
        return self


def _require_fact_check_available() -> None:
    try:
        require_fact_check_search_keys()
    except FactCheckUnavailableError as exc:
        raise HTTPException(status_code=503, detail=UNAVAILABLE_MESSAGE) from exc


async def _enforce_fact_check_limits(request: Request) -> None:
    await enforce_public_rate_limit(request, "fact_check")
    await enforce_public_web_search_limit()


@router.post(
    "/summarize",
    response_model=JobCreatedResponse,
    summary="Create a summarize job without logging in (rate limited unless logged in)",
    responses={503: {"description": "check_facts set and search API keys missing on the server"}},
)
async def create_public_summarize_job(
    payload: PublicSummarizeRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    logged_in: LoggedIn,
) -> JobCreatedResponse:
    if payload.check_facts:
        _require_fact_check_available()
    # Inside the handler so a request the body validation rejects does not spend the caller's quota.
    if not logged_in:
        await enforce_public_rate_limit(request, "summarize")
        if payload.check_facts:
            await _enforce_fact_check_limits(request)

    return await queue_summarization_job(
        payload,
        background_tasks,
        model_provider=settings.public_summary_model["model_provider"],
        model_name=settings.public_summary_model["model_name"],
        language=payload.language,
        processing_strategy="direct",
        origin="public",
        context_expansion_mode="none",
        check_facts_on_completion=payload.check_facts,
    )


@router.post(
    "/jobs/{job_id}/fact-check",
    status_code=202,
    summary="Start a fact check of a completed public summary (daily limit unless logged in)",
    responses={
        404: {"description": "No public job"},
        409: {"description": "Not startable now"},
        503: {"description": "Search API keys missing on the server"},
    },
)
async def request_public_fact_check(job_id: str, request: Request, logged_in: LoggedIn) -> None:
    log.debug("public fact check requested", job_id=job_id)
    job = await get_jobs_collection().find_one({"job_id": job_id, "origin": "public"}, {"_id": 1})
    if job is None:
        raise HTTPException(status_code=404, detail="Nie znaleziono podsumowania.")

    _require_fact_check_available()
    if not logged_in:
        await _enforce_fact_check_limits(request)
    try:
        await start_fact_check(job_id)
    except FactCheckNotAllowedError as exc:
        raise HTTPException(
            status_code=409,
            detail="Fakty tego podsumowania są już sprawdzane albo sprawdzone.",
        ) from exc

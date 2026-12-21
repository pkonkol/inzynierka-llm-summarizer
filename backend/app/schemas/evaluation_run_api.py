# schemas/evaluation_run_api.py — request/response shapes for /api/v1/research evaluation runs

from datetime import datetime
from typing import Literal, Self

from pydantic import Field, model_validator

from ..services.metrics.fact_level_judges import KEYFACT_MODEL, MAIN_JUDGE
from .base import ApiModel
from .context_expansion import ContextExpansionMode, ContextExpansionResult
from .job_api import check_context_expansion_settings
from .judges import JudgeCalibration, SourceKeyfacts, SummaryJudgement
from .shared_metrics import AiMetrics, CrossMetrics, GoldenMetrics
from .summary_spec import MatchReferenceLength, ProcessingStrategy, ResolvedLength, SummarySpec

RunStatus = Literal["pending", "running", "completed", "failed"]
EntryStatus = Literal["pending", "running", "completed", "failed"]


class JudgePassMetrics(ApiModel):
    """Progress of the judge pass, which runs separately from the run itself.

    git_sha, temperature and judge_model describe the pass as it was claimed; the judge behind a
    given score is the judge_model stored with that score.
    """

    status: Literal["pending", "running", "completed", "failed"]
    heartbeat_at: datetime | None = None
    resume_attempts: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    updated_entries: int | None = None
    skipped_entries: int | None = None
    already_scored_entries: int | None = None
    error: str | None = None
    git_sha: str | None = None
    temperature: float | None = None
    judge_model: str | None = None
    calibrated_judges_only: bool = False
    keyfact_model: str = KEYFACT_MODEL.model_id()


class EvaluationRunAggregateMetrics(ApiModel):
    # Every field is optional because the document fills up over the run's lifetime: `{}` at
    # creation, counts when the run ends, `judges` only once a judge pass is asked for.
    entry_count: int | None = None
    completed_entries: int | None = None
    failed_entries: int | None = None
    error: str | None = None
    judges: JudgePassMetrics | None = None


class EvaluationRunEntryResponse(ApiModel):
    """API-facing shape — includes title/url/golden_metrics joined from the parent set."""

    entry_id: str
    title: str
    url: str
    golden_summary: str | None
    golden_metrics: GoldenMetrics | None = None
    golden_judges: list[SummaryJudgement] = Field(default_factory=list)
    keyfacts: SourceKeyfacts | None = None
    ai_summary: str | None = None
    context_expansion: ContextExpansionResult | None = None
    resolved_length: ResolvedLength | None = None
    ai_metrics: AiMetrics | None = None
    cross_metrics: CrossMetrics | None = None
    status: EntryStatus = "pending"
    error: str | None = None


class EvaluationRunCreateRequest(ApiModel):
    model_provider: str
    model_name: str
    processing_strategy: ProcessingStrategy = "direct"
    summary_spec: SummarySpec = Field(
        default_factory=lambda: SummarySpec(length=MatchReferenceLength())
    )
    language: str = "auto"
    rate_limit_delay_ms: int = 0
    context_expansion_mode: ContextExpansionMode = "none"

    @model_validator(mode="after")
    def _check_context_expansion(self) -> Self:
        check_context_expansion_settings(
            self.context_expansion_mode, self.processing_strategy, self.summary_spec
        )
        return self


class JudgeScoreSummary(ApiModel):
    """One judge's results on one side (AI or golden) of a run.

    `judged` and `unusable` count the judgements on the entries this judge judged in the run;
    the means and shares come from the `compared` entries, the same sample on both sides.
    None when no entry could be compared.
    """

    judged: int
    unusable: int
    compared: int
    faithfulness_mean: float | None
    completeness_mean: float | None
    conciseness_mean: float | None
    repetition_share: float | None
    coherent_share: float | None
    summarization_metric_mean: float | None


class RunJudgeAggregate(ApiModel):
    judge_model: str
    ai: JudgeScoreSummary
    golden: JudgeScoreSummary
    pairwise_judged: int
    pairwise_ai_wins: int
    pairwise_golden_wins: int
    pairwise_ties: int


class EvaluationRunResponse(ApiModel):
    id: str
    evaluation_set_id: str
    evaluation_set_name: str
    model_provider: str
    model_name: str
    processing_strategy: ProcessingStrategy
    summary_spec: SummarySpec
    language: str
    context_expansion_mode: ContextExpansionMode
    status: RunStatus
    created_at: datetime
    finished_at: datetime | None = None
    entry_count: int
    git_sha: str | None = None
    temperature: float | None = None
    aggregate_metrics: EvaluationRunAggregateMetrics = Field(
        default_factory=EvaluationRunAggregateMetrics
    )
    judge_aggregates: list[RunJudgeAggregate] = Field(default_factory=list)  # one per judge model
    judge_calibration: dict[str, JudgeCalibration] = Field(default_factory=dict)


class EvaluationRunEntriesResponse(ApiModel):
    entries: list[EvaluationRunEntryResponse] = Field(default_factory=list)


class EvaluationRunListItemResponse(ApiModel):
    evaluation_run_id: str
    evaluation_set_id: str
    evaluation_set_name: str
    model_provider: str
    model_name: str
    processing_strategy: ProcessingStrategy
    language: str
    status: RunStatus
    created_at: datetime
    finished_at: datetime | None = None
    entry_count: int


class EvaluationRunCreateResponse(ApiModel):
    evaluation_run_id: str
    status: RunStatus
    created_at: datetime


class EvaluationRunResumeResponse(ApiModel):
    status: Literal["queued"]
    evaluation_run_id: str
    resume_attempts: int


class EvaluationRunDeletedResponse(ApiModel):
    status: Literal["deleted"]
    evaluation_run_id: str


class JudgesRequest(ApiModel):
    judge_model: str = MAIN_JUDGE.model_id()  # provider:name
    force: bool = False
    calibrated_judges_only: bool = (
        False  # skip SummarizationMetric and the AI-vs-golden pair, the judges without TPR/TNR
    )
    keyfact_model: str = (
        KEYFACT_MODEL.model_id()
    )  # extracts the key facts the set entries do not have yet


class JudgesQueuedResponse(ApiModel):
    status: Literal["queued"]
    run_id: str
    judge_model: str

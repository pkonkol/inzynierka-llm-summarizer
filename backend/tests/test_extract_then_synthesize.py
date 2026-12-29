"""The two-stage strategy: what each stage asks the model for and how the summary comes out."""

from typing import Any

import pytest
from langchain_core.messages import AIMessage
from langchain_core.prompt_values import PromptValue
from langchain_core.runnables import Runnable, RunnableLambda
from pydantic import BaseModel, ValidationError

from app.schemas.summary import LlmSummaryRequest
from app.schemas.summary_spec import OutputFormat, ResolvedLength, SummarySpec
from app.services.llm import _base, extract_then_synthesize

TAKEAWAYS = ["The council approved the tram line.", "Construction starts next spring."]
POINTS = ["A new tram line was approved.", "Work begins in spring."]
PROSE = "A new tram line was approved.\n\nWork begins in **spring**."
FORMATS = ["prose", "bullets"]


def _request(output_format: OutputFormat) -> LlmSummaryRequest:
    return LlmSummaryRequest(
        text="The source article says something important.",
        source_url="https://source.example/article",
        model_provider="gemini",
        model_name="gemini-3.8-flash",
        language="en",
        spec=SummarySpec(output_format=output_format),
        length=ResolvedLength(target_words=50, target_sentences=2),
        related_sources=[],
    )


class FakeModel:
    """Answers with whatever structure it is asked for and keeps the structures and prompts."""

    def __init__(self) -> None:
        self.requested: list[type[BaseModel]] = []
        self.prompts: list[str] = []

    def build_structured_llm(self, structure: type[BaseModel], *_args: object) -> Runnable:
        def answer(prompt: PromptValue) -> dict[str, Any]:
            self.requested.append(structure)
            self.prompts.append("\n".join(str(message.content) for message in prompt.to_messages()))
            if structure is _base.BulletsResponse:
                parsed: BaseModel = _base.BulletsResponse(key_takeaways=TAKEAWAYS)
            elif structure is _base.SummaryOutput:
                parsed = _base.SummaryOutput(summary=PROSE)
            else:
                parsed = structure(points=POINTS)
            return {"parsed": parsed, "raw": AIMessage(content=parsed.model_dump_json())}

        return RunnableLambda(answer)


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> FakeModel:
    fake = FakeModel()
    monkeypatch.setattr(extract_then_synthesize, "build_structured_llm", fake.build_structured_llm)
    return fake


@pytest.mark.parametrize("output_format", FORMATS)
async def test_the_first_stage_asks_for_takeaways(
    model: FakeModel, output_format: OutputFormat
) -> None:
    await extract_then_synthesize.run(_request(output_format))

    assert model.requested[0] is _base.BulletsResponse


@pytest.mark.parametrize("output_format", FORMATS)
async def test_the_takeaways_reach_the_second_prompt(
    model: FakeModel, output_format: OutputFormat
) -> None:
    await extract_then_synthesize.run(_request(output_format))

    assert len(model.prompts) == 2
    for takeaway in TAKEAWAYS:
        assert takeaway in model.prompts[1]


async def test_a_bullet_summary_asks_the_second_stage_for_points(model: FakeModel) -> None:
    await extract_then_synthesize.run(_request("bullets"))

    assert [structure.__name__ for structure in model.requested] == [
        "BulletsResponse",
        "SummaryPointsOutput",
    ]
    assert model.requested[1] is _base.SummaryPointsOutput


async def test_a_bullet_summary_is_a_markdown_list_of_the_points(model: FakeModel) -> None:
    result = await extract_then_synthesize.run(_request("bullets"))

    filled_lines = [line for line in result.summary.splitlines() if line]
    assert filled_lines == [f"- {point}" for point in POINTS]


async def test_a_prose_summary_asks_the_second_stage_for_one_text(model: FakeModel) -> None:
    await extract_then_synthesize.run(_request("prose"))

    assert model.requested[1] is _base.SummaryOutput


async def test_a_prose_summary_is_returned_unchanged(model: FakeModel) -> None:
    result = await extract_then_synthesize.run(_request("prose"))

    assert result.summary == PROSE


def test_summary_points_cannot_be_an_empty_list() -> None:
    assert hasattr(_base, "SummaryPointsOutput")

    with pytest.raises(ValidationError):
        _base.SummaryPointsOutput(points=[])

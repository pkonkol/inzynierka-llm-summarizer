from typing import NoReturn, Self

import pytest
from pydantic import BaseModel

from app.services.metrics import deepeval
from app.services.metrics.fact_level_judges import JudgeModelRef


class _Truths(BaseModel):
    truths: list[str]


class _TruthsAnswer:
    def invoke(self, prompt: str) -> _Truths:
        return _Truths(truths=[f"fact from {prompt}"])

    async def ainvoke(self, prompt: str) -> _Truths:
        return self.invoke(prompt)


class _StructuredOnlyChatModel:
    """Answers only through `with_structured_output`; a plain `invoke` means the schema was dropped."""

    def __init__(self) -> None:
        self.requested: list[tuple[type[BaseModel], str]] = []

    def bind(self, **_: object) -> Self:
        return self

    def invoke(self, prompt: str) -> NoReturn:
        raise AssertionError(f"schemaless call: {prompt}")

    def with_structured_output(self, schema: type[BaseModel], method: str) -> _TruthsAnswer:
        self.requested.append((schema, method))
        return _TruthsAnswer()


def test_deepeval_schema_steps_return_the_parsed_schema() -> None:
    chat_model = _StructuredOnlyChatModel()
    model = deepeval._LangchainDeepEvalModel(chat_model, "judge", json_mode=True)  # pyrefly: ignore

    result = model.generate_with_schema("source", schema=_Truths)

    assert result == _Truths(truths=["fact from source"])
    assert chat_model.requested == [(_Truths, "json_schema")]


async def test_deepeval_async_schema_steps_return_the_parsed_schema() -> None:
    chat_model = _StructuredOnlyChatModel()
    model = deepeval._LangchainDeepEvalModel(chat_model, "judge", json_mode=True)  # pyrefly: ignore

    result = await model.a_generate_with_schema("source", schema=_Truths)

    assert result == _Truths(truths=["fact from source"])


def test_deepeval_judge_model_is_built_once_per_judge(monkeypatch: pytest.MonkeyPatch) -> None:
    built_for: list[str] = []

    def fake_build(judge: JudgeModelRef) -> str:
        built_for.append(judge.model_id())
        return built_for[-1]

    monkeypatch.setattr(deepeval, "_judge_models", {})
    monkeypatch.setattr(deepeval, "_build_deepeval_model", fake_build)
    first_judge = JudgeModelRef("openrouter", "qwen/qwen3.8-flash")
    second_judge = JudgeModelRef("openrouter", "z-ai/glm-5.3-flash")

    first = deepeval.get_deepeval_judge_model(first_judge)
    second = deepeval.get_deepeval_judge_model(second_judge)
    first_again = deepeval.get_deepeval_judge_model(first_judge)

    assert (first, second, first_again) == (
        "openrouter:qwen/qwen3.8-flash",
        "openrouter:z-ai/glm-5.3-flash",
        "openrouter:qwen/qwen3.8-flash",
    )
    assert built_for == ["openrouter:qwen/qwen3.8-flash", "openrouter:z-ai/glm-5.3-flash"]

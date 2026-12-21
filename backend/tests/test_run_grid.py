"""run_grid against a fake backend: login, import, one run at a time, judges only on request, report."""

import itertools
import json
import sys
from pathlib import Path

import httpx
import pytest

from app.schemas.evaluation_set_api import EvaluationSetEntryImport, EvaluationSetImportRequest
from app.services.metrics.fact_level_judges import KEYFACT_MODEL, SECOND_JUDGE
from calibration import run_grid
from calibration.run_grid import (
    GridCellResult,
    ModelRef,
    authenticated_client,
    find_set,
    import_sets,
    print_failures,
    run_judges,
    wait_for_run,
)

API_URL = "http://api.test"
_JUDGE = "openrouter:tencent/hy4-flash"
_KEYFACT_MODEL = "openrouter:other/keyfact-extractor"


class FakeBackend:
    """Sets and runs in memory; every run finishes on its second poll, with its last entry failed."""

    def __init__(self, set_names: list[str]) -> None:
        self.set_names = list(set_names)
        self.requests: list[tuple[str, str]] = []
        self.imported: list[dict] = []
        self.run_requests: list[dict] = []
        self.judge_requests: list[tuple[str, dict]] = []  # (run id, body) of every POST /judges
        self.polls: dict[str, int] = {}
        self.run_finishes = True
        self.stuck_runs: set[str] = set()
        self.unreachable_polls = 0  # first polls answer 503
        self.unreachable_entry_reads = 0  # first entry reads answer 503
        self.broken_polls = False  # every poll answers 500
        # answers to the first POST /runs: a status code, or an error raised after the request was sent
        self.run_start_failures: list[int | type[httpx.TransportError]] = []
        self.judge_pass_outcome: dict = {"status": "completed", "error": None}
        self.runs_accepted: int | None = None  # later POST /runs get 500

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        sends_body = request.method == "POST" and request.content
        if sends_body and request.headers.get("content-type") != "application/json":
            return httpx.Response(422, json={"detail": "body is not JSON"})
        if path == "/auth/token":
            return httpx.Response(200, json={"token": "jwt"})
        if path == "/api/v1/research/evaluation-sets" and request.method == "GET":
            return httpx.Response(200, json=[_set_item(name) for name in self.set_names])
        if path == "/api/v1/research/evaluation-sets":
            body = json.loads(request.content)
            self.imported.append(body)
            return httpx.Response(200, json=_created_set(body["name"], len(body["entries"])))
        if path.endswith("/runs") and request.method == "POST":
            self.run_requests.append(json.loads(request.content))
            if self.run_start_failures:
                failure = self.run_start_failures.pop(0)
                if isinstance(failure, int):
                    return httpx.Response(failure, json={"detail": "proxy"})
                raise failure("no answer", request=request)
            if self.runs_accepted is not None and len(self.polls) >= self.runs_accepted:
                return httpx.Response(500, json={"detail": "backend restarted"})
            run_id = f"run-{len(self.polls)}"
            self.polls[run_id] = 0
            return httpx.Response(
                200,
                json={
                    "evaluation_run_id": run_id,
                    "status": "pending",
                    "created_at": "2026-11-22T00:00:00Z",
                },
            )
        if path.endswith("/judges"):
            self.judge_requests.append((path.split("/")[-2], json.loads(request.content)))
            return httpx.Response(200, json={"status": "queued", "run_id": path.split("/")[-2]})
        if path.endswith("/entries") and self.unreachable_entry_reads:
            self.unreachable_entry_reads -= 1
            return httpx.Response(503, json={"detail": "restarting"})
        if path.endswith("/entries"):
            return httpx.Response(
                200, json={"entries": [_entry("ok", None), _entry("bad", "boom")]}
            )
        if self.broken_polls:
            return httpx.Response(500, json={"detail": "bug"})
        if self.unreachable_polls:
            self.unreachable_polls -= 1
            return httpx.Response(503, json={"detail": "cold start"})
        run_id = path.rsplit("/", 1)[-1]
        if run_id not in self.polls:
            return httpx.Response(404, json={"detail": "run not found"})
        self.polls[run_id] += 1
        runs = self.run_finishes and run_id not in self.stuck_runs
        finished = runs and self.polls[run_id] >= 2
        status = "completed" if finished else "running"
        judge_pass = self.judge_pass_outcome if finished else None
        return httpx.Response(200, json=_run(run_id, status, judge_pass))


def _set_item(name: str) -> dict:
    return {
        "evaluation_set_id": f"id-{name}",
        "name": name,
        "language": "pl" if name.endswith("psc") else "en",
        "entry_count": 12,
        "run_count": 0,
        "created_at": "2026-11-22T00:00:00Z",
        "entries_with_metrics": 0,
    }


def _created_set(name: str, entry_count: int) -> dict:
    return {
        "evaluation_set_id": f"id-{name}",
        "name": name,
        "language": "en",
        "entry_count": entry_count,
        "created_at": "2026-11-22T00:00:00Z",
    }


def _run(run_id: str, status: str, judge_pass: dict | None) -> dict:
    return {
        "id": run_id,
        "evaluation_set_id": "id-a",
        "evaluation_set_name": "a",
        "model_provider": "ollama",
        "model_name": "qwen3.5:0.8b",
        "processing_strategy": "direct",
        "summary_spec": {},
        "language": "auto",
        "context_expansion_mode": "none",
        "status": status,
        "created_at": "2026-11-22T00:00:00Z",
        "entry_count": 2,
        "aggregate_metrics": {"judges": judge_pass},
    }


def _entry(title: str, error: str | None) -> dict:
    return {
        "entry_id": title,
        "title": title,
        "url": f"doc://{title}",
        "golden_summary": "Summary.",
        "status": "failed" if error else "completed",
        "error": error,
    }


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> FakeBackend:
    fake = FakeBackend(["a", "b"])
    real_client = httpx.Client

    def client_with_fake_backend(*args: object, **kwargs: object) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(fake.handle)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", client_with_fake_backend)
    monkeypatch.setattr(run_grid.time, "sleep", lambda _seconds: None)
    return fake


def _write_set_file(tmp_path: Path, name: str, compute_golden_metrics: bool) -> Path:
    path = tmp_path / f"{name}.json"
    entry = EvaluationSetEntryImport(
        input_text="Text.", golden_summary="Summary.", title="T", url="doc://1"
    )
    request = EvaluationSetImportRequest(
        name=name, entries=[entry], compute_golden_metrics=compute_golden_metrics
    )
    path.write_text(request.model_dump_json(), "utf-8")
    return path


def test_model_ref_splits_on_first_colon() -> None:
    assert ModelRef.parse("ollama:qwen3.5:0.8b") == ModelRef("ollama", "qwen3.5:0.8b")
    with pytest.raises(ValueError, match="PROVIDER:MODEL"):
        ModelRef.parse("qwen3.5")


def test_authenticated_client_fails_on_wrong_password(monkeypatch: pytest.MonkeyPatch) -> None:
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda *args, **kwargs: real_client(
            *args, **kwargs, transport=httpx.MockTransport(lambda _request: httpx.Response(401))
        ),
    )

    with pytest.raises(httpx.HTTPStatusError, match="401"):
        authenticated_client(API_URL, "wrong")


def test_import_sets_rejects_an_existing_name(backend: FakeBackend, tmp_path: Path) -> None:
    client = authenticated_client(API_URL, "secret")
    files = [_write_set_file(tmp_path, "new", True), _write_set_file(tmp_path, "a", False)]

    with pytest.raises(ValueError, match="a set named a already exists"):
        import_sets(client, files)
    assert backend.imported == []


def test_import_sets_turns_golden_metrics_off(backend: FakeBackend, tmp_path: Path) -> None:
    client = authenticated_client(API_URL, "secret")

    import_sets(client, [_write_set_file(tmp_path, "new", True)])

    assert [body["compute_golden_metrics"] for body in backend.imported] == [False]


def test_find_set_rejects_missing_and_ambiguous_names(backend: FakeBackend) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.set_names.append("a")

    with pytest.raises(ValueError, match="found 0"):
        find_set(client, "missing")
    with pytest.raises(ValueError, match="found 2"):
        find_set(client, "a")


def test_run_grid_starts_each_run_after_the_previous_one_finished(backend: FakeBackend) -> None:
    client = authenticated_client(API_URL, "secret")

    results = run_grid.run_grid(client, ["a", "b"], [ModelRef("ollama", "m")], ["direct"], None)

    run_traffic = [
        (method, path.rsplit("/", 1)[-1])
        for method, path in backend.requests
        if "/runs" in path and not path.endswith("/entries")
    ]
    assert run_traffic == [
        ("POST", "runs"),
        ("GET", "run-0"),
        ("GET", "run-0"),
        ("POST", "runs"),
        ("GET", "run-1"),
        ("GET", "run-1"),
    ]
    assert [result.status for result in results] == ["completed", "completed"]


def test_run_grid_skips_the_judges_without_the_flag(backend: FakeBackend) -> None:
    client = authenticated_client(API_URL, "secret")

    run_grid.run_grid(client, ["a"], [ModelRef("ollama", "m")], ["direct"], None)
    assert not any(path.endswith("/judges") for _method, path in backend.requests)

    run_grid.run_grid(client, ["a"], [ModelRef("ollama", "m")], ["direct"], _JUDGE)
    assert ("POST", "/api/v1/research/runs/run-1/judges") in backend.requests


def test_wait_for_run_raises_after_timeout(
    backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.run_finishes = False
    backend.polls["stuck"] = 0
    clock = iter([0.0, 10.0, 31.0])
    monkeypatch.setattr(run_grid.time, "monotonic", lambda: next(clock))

    with pytest.raises(TimeoutError, match="run stuck"):
        wait_for_run(client, "stuck", 30)


def test_a_timed_out_run_becomes_a_row_and_the_grid_goes_on(
    backend: FakeBackend, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.stuck_runs.add("run-0")
    clock = itertools.count(0.0, 600.0)
    monkeypatch.setattr(run_grid.time, "monotonic", lambda: next(clock))

    results = run_grid.run_grid(client, ["a", "b"], [ModelRef("ollama", "m")], ["direct"], _JUDGE)
    print_failures(results)

    assert [result.status for result in results] == ["timeout", "completed"]
    assert [result.judges_status for result in results] == ["skipped", "completed"]
    report = capsys.readouterr().out
    assert "| a | ollama:m | direct | run-0 | timeout |" in report
    assert "- a / ollama:m / direct: run run-0 timed out" in report


def test_polling_survives_a_briefly_unreachable_backend(backend: FakeBackend) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.unreachable_polls = 2

    results = run_grid.run_grid(client, ["a"], [ModelRef("ollama", "m")], ["direct"], None)

    assert [result.status for result in results] == ["completed"]


def test_polling_stops_on_a_client_error(backend: FakeBackend) -> None:
    client = authenticated_client(API_URL, "secret")

    with pytest.raises(httpx.HTTPStatusError, match="404"):
        wait_for_run(client, "missing", 30)


def test_report_rows_and_failures(backend: FakeBackend, capsys: pytest.CaptureFixture[str]) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.judge_pass_outcome = {"status": "failed", "error": "no GEMINI_API_KEY\nTraceback ..."}
    results: list[GridCellResult] = run_grid.run_grid(
        client, ["a"], [ModelRef("ollama", "m")], ["direct"], _JUDGE
    )

    print_failures(results)

    report = capsys.readouterr().out
    assert "| a | ollama:m | direct | run-0 | completed |" in report
    assert "| 1 | 1 | failed |" in report
    assert "- a / ollama:m / direct: bad: boom" in report
    assert "- a / ollama:m / direct: judge pass: no GEMINI_API_KEY Traceback ..." in report


def test_report_marks_the_judges_off_without_the_flag(
    backend: FakeBackend, capsys: pytest.CaptureFixture[str]
) -> None:
    client = authenticated_client(API_URL, "secret")

    run_grid.run_grid(client, ["a"], [ModelRef("ollama", "m")], ["direct"], None)

    assert "| 1 | 1 | off |" in capsys.readouterr().out


def test_report_marks_the_judges_skipped_when_the_run_failed(
    backend: FakeBackend, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    original_handle = backend.handle

    def failed_run(request: httpx.Request) -> httpx.Response:
        response = original_handle(request)
        if (
            request.method == "GET"
            and "/runs/run-" in request.url.path
            and not request.url.path.endswith("/entries")
        ):
            body = response.json()
            body["status"] = "failed" if body["status"] == "completed" else body["status"]
            return httpx.Response(200, json=body)
        return response

    monkeypatch.setattr(backend, "handle", failed_run)
    client = authenticated_client(API_URL, "secret")

    run_grid.run_grid(client, ["a"], [ModelRef("ollama", "m")], ["direct"], _JUDGE)

    assert "| failed | 0 | 1 | 1 | skipped |" in capsys.readouterr().out


def test_finished_rows_are_printed_before_the_grid_aborts(
    backend: FakeBackend, capsys: pytest.CaptureFixture[str]
) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.runs_accepted = 1

    with pytest.raises(httpx.HTTPStatusError, match="500"):
        run_grid.run_grid(client, ["a", "b"], [ModelRef("ollama", "m")], ["direct"], None)

    assert "| a | ollama:m | direct | run-0 | completed |" in capsys.readouterr().out


def test_run_grid_runs_a_repeated_set_once(backend: FakeBackend) -> None:
    client = authenticated_client(API_URL, "secret")

    results = run_grid.run_grid(client, ["a", "a"], [ModelRef("ollama", "m")], ["direct"], None)

    assert [result.set_name for result in results] == ["a"]


def test_run_grid_asks_for_summaries_in_the_set_language(backend: FakeBackend) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.set_names.append("psc")

    run_grid.run_grid(client, ["a", "psc"], [ModelRef("ollama", "m")], ["direct"], None)

    assert [body["language"] for body in backend.run_requests] == ["en", "pl"]


def test_reading_entries_survives_a_backend_restart(backend: FakeBackend) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.unreachable_entry_reads = 2

    results = run_grid.run_grid(client, ["a"], [ModelRef("ollama", "m")], ["direct"], None)

    assert [len(result.failed_entries) for result in results] == [1]


def test_a_lost_response_to_starting_a_run_is_not_retried(backend: FakeBackend) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.run_start_failures = [httpx.ReadTimeout]

    with pytest.raises(httpx.ReadTimeout):
        run_grid.run_grid(client, ["a"], [ModelRef("ollama", "m")], ["direct"], None)
    assert len(backend.run_requests) == 1


def test_a_proxy_error_on_starting_a_run_is_not_retried(backend: FakeBackend) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.run_start_failures = [502]

    with pytest.raises(httpx.HTTPStatusError, match="502"):
        run_grid.run_grid(client, ["a"], [ModelRef("ollama", "m")], ["direct"], None)
    assert len(backend.run_requests) == 1


def test_starting_a_run_survives_a_cold_start(backend: FakeBackend) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.run_start_failures = [httpx.ConnectTimeout, 503]

    results = run_grid.run_grid(client, ["a"], [ModelRef("ollama", "m")], ["direct"], None)

    assert [result.status for result in results] == ["completed"]
    assert len(backend.run_requests) == 3


def _run_judge_command(monkeypatch: pytest.MonkeyPatch, *arguments: str) -> None:
    monkeypatch.setattr(sys, "argv", ["run_grid", "judge", *arguments, "--api-url", API_URL])
    run_grid.main()


def test_run_judges_sends_calibrated_judges_only_in_the_request_body(backend: FakeBackend) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.polls["run-9"] = 0

    run_judges(client, "run-9", _JUDGE, 30, calibrated_judges_only=True)

    assert backend.judge_requests == [
        (
            "run-9",
            {
                "judge_model": _JUDGE,
                "force": False,
                "calibrated_judges_only": True,
                "keyfact_model": KEYFACT_MODEL.model_id(),
            },
        )
    ]


def test_run_judges_sends_the_keyfact_model_in_the_request_body(backend: FakeBackend) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.polls["run-9"] = 0

    run_judges(client, "run-9", _JUDGE, 30, keyfact_model=_KEYFACT_MODEL)

    assert [body["keyfact_model"] for _run_id, body in backend.judge_requests] == [_KEYFACT_MODEL]


def test_judge_existing_runs_hands_the_keyfact_model_to_every_judge_pass(
    backend: FakeBackend,
) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.polls.update({"r1": 0, "r2": 0})

    run_grid.judge_existing_runs(client, ["r1", "r2"], _JUDGE, False, _KEYFACT_MODEL)

    assert [(run_id, body["keyfact_model"]) for run_id, body in backend.judge_requests] == [
        ("r1", _KEYFACT_MODEL),
        ("r2", _KEYFACT_MODEL),
    ]


def test_run_judges_asks_for_all_judges_by_default(backend: FakeBackend) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.polls["run-9"] = 0

    run_judges(client, "run-9", _JUDGE, 30)

    assert [body["calibrated_judges_only"] for _run_id, body in backend.judge_requests] == [False]


def test_judge_subcommand_judges_the_given_runs_one_after_another(
    backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.polls.update({"r1": 0, "r2": 0})

    _run_judge_command(monkeypatch, "--runs", "r1", "r2", "--judge", _JUDGE)

    assert [run_id for run_id, _body in backend.judge_requests] == ["r1", "r2"]
    run_traffic = [
        (method, path.split("/")[-2] if path.endswith("/judges") else path.split("/")[-1])
        for method, path in backend.requests
        if "/runs/" in path and not path.endswith("/entries")
    ]
    first_post = run_traffic.index(("POST", "r1"))
    second_post = run_traffic.index(("POST", "r2"))
    assert ("GET", "r1") in run_traffic[first_post:second_post]


def test_judge_subcommand_defaults_to_the_second_judge_with_all_judges_on(
    backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.polls["r1"] = 0

    _run_judge_command(monkeypatch, "--runs", "r1")

    assert backend.judge_requests == [
        (
            "r1",
            {
                "judge_model": SECOND_JUDGE.model_id(),
                "force": False,
                "calibrated_judges_only": False,
                "keyfact_model": KEYFACT_MODEL.model_id(),
            },
        )
    ]


def test_judge_subcommand_passes_the_keyfact_model_option_on(
    backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.polls["r1"] = 0

    _run_judge_command(monkeypatch, "--runs", "r1", "--keyfact-model", _KEYFACT_MODEL)

    assert [body["keyfact_model"] for _run_id, body in backend.judge_requests] == [_KEYFACT_MODEL]


def test_judge_subcommand_passes_the_calibrated_judges_only_flag_on(
    backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.polls["r1"] = 0

    _run_judge_command(monkeypatch, "--runs", "r1", "--calibrated-judges-only")

    assert [body["calibrated_judges_only"] for _run_id, body in backend.judge_requests] == [True]


def test_judge_subcommand_creates_no_run_and_imports_no_set(
    backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.polls["r1"] = 0

    _run_judge_command(monkeypatch, "--runs", "r1")

    assert backend.run_requests == []
    assert backend.imported == []


def test_failures_list_a_failed_judge_pass_without_an_error(
    backend: FakeBackend, capsys: pytest.CaptureFixture[str]
) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.judge_pass_outcome = {"status": "failed", "error": None}
    results = run_grid.run_grid(client, ["a"], [ModelRef("ollama", "m")], ["direct"], _JUDGE)

    print_failures(results)

    assert "- a / ollama:m / direct: judge pass: None" in capsys.readouterr().out


def _answer_run_reads_with_500(
    backend: FakeBackend, monkeypatch: pytest.MonkeyPatch, times: int
) -> None:
    """The first `times` GETs of a run (not of its entries) answer 500, as the backend does mid-outage."""
    original_handle = backend.handle
    remaining = {"count": times}

    def failing_run_reads(request: httpx.Request) -> httpx.Response:
        is_run_read = (
            request.method == "GET"
            and "/runs/" in request.url.path
            and not request.url.path.endswith("/entries")
        )
        if is_run_read and remaining["count"] > 0:
            remaining["count"] -= 1
            backend.requests.append((request.method, request.url.path))
            return httpx.Response(500, json={"detail": "database unreachable"})
        return original_handle(request)

    monkeypatch.setattr(backend, "handle", failing_run_reads)


def test_polling_a_run_survives_a_server_error_during_a_database_outage(
    backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.polls["run-9"] = 0
    _answer_run_reads_with_500(backend, monkeypatch, times=3)
    client = authenticated_client(API_URL, "secret")

    run = wait_for_run(client, "run-9", 30)

    assert run.status == "completed"
    assert backend.requests.count(("GET", "/api/v1/research/runs/run-9")) == 5


def test_polling_a_judge_pass_survives_a_server_error_during_a_database_outage(
    backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.polls["run-9"] = 0
    _answer_run_reads_with_500(backend, monkeypatch, times=3)
    client = authenticated_client(API_URL, "secret")

    judge_pass = run_judges(client, "run-9", _JUDGE, 30)

    assert judge_pass.status == "completed"


def test_a_server_error_that_never_clears_ends_at_the_poll_deadline(
    backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.polls["broken"] = 0
    backend.broken_polls = True
    clock = itertools.count(0.0, 10.0)
    monkeypatch.setattr(run_grid.time, "monotonic", lambda: next(clock))

    with pytest.raises(TimeoutError):
        wait_for_run(client, "broken", 30)
    assert backend.requests.count(("GET", "/api/v1/research/runs/broken")) > 1


def test_a_server_error_on_starting_a_run_is_not_retried(backend: FakeBackend) -> None:
    client = authenticated_client(API_URL, "secret")
    backend.run_start_failures = [500]

    with pytest.raises(httpx.HTTPStatusError, match="500"):
        run_grid.run_grid(client, ["a"], [ModelRef("ollama", "m")], ["direct"], None)
    assert len(backend.run_requests) == 1


def test_a_server_error_on_starting_a_judge_pass_is_not_retried(
    backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_handle = backend.handle

    def judges_endpoint_answers_500(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/judges"):
            backend.requests.append((request.method, request.url.path))
            return httpx.Response(500, json={"detail": "database unreachable"})
        return original_handle(request)

    monkeypatch.setattr(backend, "handle", judges_endpoint_answers_500)
    client = authenticated_client(API_URL, "secret")
    backend.polls["run-9"] = 0

    with pytest.raises(httpx.HTTPStatusError, match="500"):
        run_judges(client, "run-9", _JUDGE, 30)
    assert backend.requests.count(("POST", "/api/v1/research/runs/run-9/judges")) == 1

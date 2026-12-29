"""Admin and reviewer accounts: issuing tokens, the auth dependencies and what each role may do."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jwt
import pytest
from fastapi import Depends, FastAPI
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core import auth
from app.core.config import Settings, settings
from app.main import app

ADMIN_PASSWORD = "admin-password"  # noqa: S105
REVIEWER_PASSWORD = "reviewer-password"  # noqa: S105
SUPERVISOR_PASSWORD = "promotor-zażółć-gęślą"  # noqa: S105
REVIEWERS = {"reviewer": REVIEWER_PASSWORD, "supervisor": SUPERVISOR_PASSWORD}
JWT_SECRET = "k" * 32
OTHER_JWT_SECRET = "o" * 32
WRONG_PASSWORD_DETAIL = "Nieprawidłowe hasło."  # noqa: S105
REVIEWER_REFUSAL_DETAIL = (
    "Konto recenzenta ma podgląd i nowe streszczenia. Ta operacja wymaga hasła administratora."
)
ROLES = ["admin", "reviewer"]


def _set_reviewers(monkeypatch: pytest.MonkeyPatch, passwords: dict[str, str]) -> None:
    secrets = {name: SecretStr(password) for name, password in passwords.items()}
    # pydantic refuses setattr for an undeclared field; the default test below pins the declaration
    monkeypatch.setitem(settings.__dict__, "reviewer_secrets", secrets)


@pytest.fixture(autouse=True)
def auth_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "auth_secret", SecretStr(ADMIN_PASSWORD))
    monkeypatch.setattr(settings, "jwt_secret", SecretStr(JWT_SECRET))
    _set_reviewers(monkeypatch, REVIEWERS)


@pytest.fixture
def client() -> TestClient:
    """The real application without its lifespan, so no database is ever connected."""
    return TestClient(app, raise_server_exceptions=False)


def _guarded_client(dependency_name: str) -> TestClient:
    guarded_app = FastAPI()

    @guarded_app.get("/guarded", dependencies=[Depends(getattr(auth, dependency_name))])
    def guarded() -> None:
        return None

    return TestClient(guarded_app, raise_server_exceptions=False)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _credentials(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def _signed(claims: dict[str, Any], key: str = JWT_SECRET) -> str:
    return jwt.encode(claims, key, algorithm="HS256")


def _in_an_hour() -> datetime:
    return datetime.now(UTC) + timedelta(hours=1)


def _claims_of(token: str) -> dict[str, Any]:
    return jwt.decode(token, JWT_SECRET, algorithms=["HS256"])


INVALID_TOKENS: list[tuple[str, Callable[[], str]]] = [
    ("broken", lambda: "not-a-token"),
    (
        "expired",
        lambda: _signed({"role": "admin", "exp": datetime.now(UTC) - timedelta(minutes=1)}),
    ),
    ("other_key", lambda: _signed({"role": "admin", "exp": _in_an_hour()}, OTHER_JWT_SECRET)),
    ("no_role", lambda: _signed({"exp": _in_an_hour()})),
    ("unknown_role", lambda: _signed({"role": "superuser", "exp": _in_an_hour()})),
]
INVALID_TOKEN_PARAMS = [pytest.param(make, id=name) for name, make in INVALID_TOKENS]


# ---------------------------------------------------------------- settings and login


def test_reviewer_secrets_default_to_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REVIEWER_SECRETS", raising=False)

    assert "reviewer_secrets" in Settings.model_fields
    assert Settings(_env_file=None).reviewer_secrets == {}


@pytest.mark.parametrize(
    ("password", "role"),
    [
        pytest.param(ADMIN_PASSWORD, "admin", id="author"),
        pytest.param(REVIEWER_PASSWORD, "reviewer", id="first_reviewer"),
        pytest.param(SUPERVISOR_PASSWORD, "reviewer", id="second_reviewer_polish_letters"),
    ],
)
def test_login_gives_a_token_with_the_role_of_the_password(
    client: TestClient, password: str, role: str
) -> None:
    response = client.post("/auth/token", json={"password": password})

    assert response.status_code == 200
    token = response.json()["token"]
    assert jwt.get_unverified_header(token)["alg"] == "HS256"
    claims = _claims_of(token)
    assert claims["role"] == role
    assert claims["exp"] > datetime.now(UTC).timestamp()


def test_login_accepts_an_author_password_with_polish_letters(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "auth_secret", SecretStr("hasło-autora-źdźbło"))

    response = client.post("/auth/token", json={"password": "hasło-autora-źdźbło"})

    assert response.status_code == 200
    assert _claims_of(response.json()["token"])["role"] == "admin"


@pytest.mark.parametrize(
    "password",
    [
        pytest.param("wrong-password", id="ascii"),
        pytest.param("błędne-hasło", id="polish_letters"),
    ],
)
def test_login_with_a_wrong_password_is_401(client: TestClient, password: str) -> None:
    response = client.post("/auth/token", json={"password": password})

    assert response.status_code == 401
    assert response.json()["detail"] == WRONG_PASSWORD_DETAIL


def test_login_with_an_empty_password_and_no_reviewers_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_reviewers(monkeypatch, {})

    response = client.post("/auth/token", json={"password": ""})

    assert response.status_code == 401


@pytest.mark.parametrize("role", ROLES)
def test_create_token_signs_the_role_and_an_expiry_with_hs256(role: str) -> None:
    token = auth.create_token(role)

    assert jwt.get_unverified_header(token)["alg"] == "HS256"
    claims = _claims_of(token)
    assert claims["role"] == role
    assert claims["exp"] > datetime.now(UTC).timestamp()


# ---------------------------------------------------------------- dependencies


@pytest.mark.parametrize("role", ROLES)
def test_require_auth_lets_both_roles_through(role: str) -> None:
    response = _guarded_client("require_auth").get(
        "/guarded", headers=_bearer(auth.create_token(role))
    )

    assert response.status_code == 200


def test_require_admin_lets_the_admin_through() -> None:
    response = _guarded_client("require_admin").get(
        "/guarded", headers=_bearer(auth.create_token("admin"))
    )

    assert response.status_code == 200


def test_require_admin_refuses_the_reviewer_with_403() -> None:
    response = _guarded_client("require_admin").get(
        "/guarded", headers=_bearer(auth.create_token("reviewer"))
    )

    assert response.status_code == 403
    assert response.json()["detail"] == REVIEWER_REFUSAL_DETAIL


@pytest.mark.parametrize("dependency_name", ["require_auth", "require_admin"])
def test_a_request_without_a_token_is_401(dependency_name: str) -> None:
    response = _guarded_client(dependency_name).get("/guarded")

    assert response.status_code == 401


@pytest.mark.parametrize("make_token", INVALID_TOKEN_PARAMS)
@pytest.mark.parametrize("dependency_name", ["require_auth", "require_admin"])
def test_a_request_with_an_invalid_token_is_401(
    dependency_name: str, make_token: Callable[[], str]
) -> None:
    response = _guarded_client(dependency_name).get("/guarded", headers=_bearer(make_token()))

    assert response.status_code == 401


@pytest.mark.parametrize("dependency_name", ["require_auth", "require_admin"])
def test_with_auth_disabled_no_token_is_needed(
    monkeypatch: pytest.MonkeyPatch, dependency_name: str
) -> None:
    monkeypatch.setattr(settings, "auth_enabled", False)

    response = _guarded_client(dependency_name).get("/guarded")

    assert response.status_code == 200


@pytest.mark.parametrize("role", ROLES)
def test_is_logged_in_is_true_for_a_valid_token_of_either_role(role: str) -> None:
    assert auth.is_logged_in(_credentials(auth.create_token(role))) is True


def test_is_logged_in_is_false_without_a_token() -> None:
    assert auth.is_logged_in(None) is False


@pytest.mark.parametrize("make_token", INVALID_TOKEN_PARAMS)
def test_is_logged_in_is_false_for_an_invalid_token(make_token: Callable[[], str]) -> None:
    assert auth.is_logged_in(_credentials(make_token())) is False


def test_is_logged_in_is_false_when_auth_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    token = auth.create_token("admin")
    monkeypatch.setattr(settings, "auth_enabled", False)

    assert auth.is_logged_in(_credentials(token)) is False


# ---------------------------------------------------------------- rights on the application routes


@pytest.mark.parametrize(
    ("method", "path"),
    [
        pytest.param("DELETE", "/api/v1/jobs/job-1", id="delete_job"),
        pytest.param("POST", "/api/v1/research/evaluation-sets", id="import_set"),
        pytest.param(
            "POST",
            "/api/v1/research/evaluation-sets/set-1/golden-metrics",
            id="start_golden_metrics",
        ),
        pytest.param("DELETE", "/api/v1/research/evaluation-sets/set-1", id="delete_set"),
        pytest.param("POST", "/api/v1/research/evaluation-sets/set-1/runs", id="create_run"),
        pytest.param("POST", "/api/v1/research/runs/run-1/judges", id="judges"),
        pytest.param("POST", "/api/v1/research/runs/run-1/resume", id="resume_run"),
        pytest.param("DELETE", "/api/v1/research/runs/run-1", id="delete_run"),
    ],
)
def test_the_reviewer_is_refused_an_admin_operation(
    client: TestClient, method: str, path: str
) -> None:
    response = client.request(method, path, headers=_bearer(auth.create_token("reviewer")))

    assert response.status_code == 403
    assert response.json()["detail"] == REVIEWER_REFUSAL_DETAIL


def test_the_reviewer_is_refused_saving_calibration_labels(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "calibration_data_dir", tmp_path)

    response = client.put(
        "/api/v1/research/calibration/labels/summary-1",
        headers=_bearer(auth.create_token("reviewer")),
    )

    assert response.status_code == 403
    assert response.json()["detail"] == REVIEWER_REFUSAL_DETAIL


def test_the_reviewer_may_request_a_new_summary(client: TestClient) -> None:
    response = client.post(
        "/api/v1/jobs/summarize", json={}, headers=_bearer(auth.create_token("reviewer"))
    )

    # An empty body fails validation, which is only reached once the role has been accepted
    assert response.status_code == 422

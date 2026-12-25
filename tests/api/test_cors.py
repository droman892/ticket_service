import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.api.cors import allow_origins
from src.config import Settings
from src.main import app

PORTAL = "https://portal.example.com"


@pytest.fixture
def portal_client() -> TestClient:
    small_app = FastAPI()

    @small_app.get("/limited")
    async def limited() -> None:
        raise HTTPException(status_code=429, headers={"Retry-After": "30"})

    allow_origins(small_app, [PORTAL])
    return TestClient(small_app)


def test_a_listed_website_can_read_an_answer_and_its_wait_time(portal_client: TestClient) -> None:
    response = portal_client.get("/limited", headers={"Origin": PORTAL})

    assert response.headers["access-control-allow-origin"] == PORTAL
    exposed = response.headers["access-control-expose-headers"].lower()
    assert "retry-after" in exposed
    assert "x-request-id" in exposed
    assert "access-control-allow-credentials" not in response.headers


@pytest.mark.parametrize(
    "origin",
    ["https://evil.example", "http://portal.example.com", "https://portal.example.com.evil.example", "null"],
)
def test_no_other_website_can(portal_client: TestClient, origin: str) -> None:
    response = portal_client.get("/limited", headers={"Origin": origin})

    assert "access-control-allow-origin" not in response.headers


def _preflight(client: TestClient, method: str) -> int:
    return client.options(
        "/limited",
        headers={
            "Origin": PORTAL,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": "authorization, content-type",
        },
    ).status_code


def test_a_preflight_allows_only_the_methods_the_api_uses(portal_client: TestClient) -> None:
    assert _preflight(portal_client, "PATCH") == 200
    assert _preflight(portal_client, "DELETE") == 400


def test_no_website_is_allowed_unless_configured() -> None:
    # The suite sets no CORS_ALLOWED_ORIGINS, so this is the default.
    response = TestClient(app).get("/openapi.json", headers={"Origin": PORTAL})

    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


def _origins(value: str) -> list[str]:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url="postgresql://localhost/x",
        jwt_secret="x" * 32,
        cors_allowed_origins=value,
    ).cors_origins


def test_origins_are_split_on_commas() -> None:
    assert _origins("") == []
    assert _origins(f"{PORTAL}, http://localhost:5173 ,") == [PORTAL, "http://localhost:5173"]


@pytest.mark.parametrize(
    "value",
    [
        "*",
        "https://*.example.com",
        "portal.example.com",
        "https://portal.example.com/",
        "https://portal.example.com/app",
        "https://PORTAL.example.com",
        "https://portal.example.com:443",
        "https://portal.example.com:port",
        "https://user@portal.example.com",
        "http://portal.example.com",
        "ftp://portal.example.com",
        "null",
        f"{PORTAL},*",
    ],
)
def test_an_origin_that_could_never_match_or_is_too_wide_stops_startup(value: str) -> None:
    with pytest.raises(ValidationError) as exc_info:
        _origins(value)

    assert exc_info.value.errors()[0]["loc"] == ("cors_allowed_origins",)

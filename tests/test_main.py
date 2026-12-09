import logging
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from src import main as app_main
from src.config import get_settings
from src.core.logging import JsonFormatter
from src.main import app


def test_app_boots_and_serves_openapi_schema() -> None:
    client = TestClient(app)

    response = client.get("/openapi.json")

    assert response.status_code == 200
    assert response.json()["info"]["title"] == "Ticket Service"


@pytest.fixture
def restore_logging() -> Iterator[None]:
    """Startup replaces the root and server loggers' handlers, which would
    otherwise take output away from pytest's capture for every later test."""
    names = ["", "uvicorn", "uvicorn.error", "uvicorn.access"]
    saved = {
        name: (
            logging.getLogger(name).handlers[:],
            logging.getLogger(name).filters[:],
            logging.getLogger(name).level,
            logging.getLogger(name).propagate,
        )
        for name in names
    }
    disabled = logging.getLogger("uvicorn.access").disabled
    yield
    for name, (handlers, filters, level, propagate) in saved.items():
        logger = logging.getLogger(name)
        logger.handlers = handlers
        logger.filters = filters
        logger.setLevel(level)
        logger.propagate = propagate
    logging.getLogger("uvicorn.access").disabled = disabled


@pytest.mark.usefixtures("restore_logging")
def test_startup_applies_log_level_and_json_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings().model_copy(update={"log_level": "WARNING"})
    monkeypatch.setattr(app_main, "get_settings", lambda: settings)

    # Entering the client runs the app's lifespan, as a server start does.
    with TestClient(app):
        root = logging.getLogger()
        assert root.level == logging.WARNING
        assert [type(handler.formatter) for handler in root.handlers] == [JsonFormatter]

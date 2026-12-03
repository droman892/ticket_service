"""RequestModel's NUL check reaches into nested models.

No request schema nests a model today. These tests make sure one that does
later is covered without anyone remembering to make the nested model a
RequestModel too, because a plain BaseModel is what people reach for.
"""

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ValidationError

from src.api.errors import validation_error_handler
from src.schemas.common import NUL_MESSAGE, RequestModel


class Contact(BaseModel):
    name: str


class Wrapper(BaseModel):
    contact: Contact


class NestedBody(RequestModel):
    contact: Contact | None = None
    contacts: list[Contact] = []
    by_role: dict[str, Contact] = {}
    wrapper: Wrapper | None = None


async def test_a_nul_inside_a_nested_plain_model_is_a_422_naming_the_field() -> None:
    app = FastAPI()
    app.add_exception_handler(RequestValidationError, validation_error_handler)

    @app.post("/nested")
    async def nested(body: NestedBody) -> dict[str, str]:
        return {"status": "accepted"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/nested", json={"contact": {"name": "Ac\u0000me"}})

    assert response.status_code == 422
    assert response.json() == {
        "detail": "Request validation failed",
        "errors": [{"field": "contact", "location": "body", "message": NUL_MESSAGE}],
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("contacts", [{"name": "ok"}, {"name": "Ac\u0000me"}]),
        ("by_role", {"owner": {"name": "Ac\u0000me"}}),
        ("wrapper", {"contact": {"name": "Ac\u0000me"}}),
    ],
)
def test_a_nul_in_a_plain_model_inside_a_list_dict_or_another_model_is_rejected(field: str, value: Any) -> None:
    with pytest.raises(ValidationError) as excinfo:
        NestedBody.model_validate({field: value})

    [error] = excinfo.value.errors()
    assert error["loc"] == (field,)
    assert NUL_MESSAGE in error["msg"]


def test_nested_plain_models_without_a_nul_are_accepted() -> None:
    body = NestedBody.model_validate(
        {
            "contact": {"name": "Acme"},
            "contacts": [{"name": "Globex"}],
            "by_role": {"owner": {"name": "Initech"}},
            "wrapper": {"contact": {"name": "Umbrella"}},
        }
    )

    assert body.wrapper is not None
    assert body.wrapper.contact.name == "Umbrella"

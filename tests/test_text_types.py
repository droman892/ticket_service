"""The shared text types in src/schemas/common.py, checked on their own.

RequestModel also rejects NUL in every body field, so these tests use the
types outside it. That is the case the types must still be safe in: a
plain BaseModel, a TypeAdapter or a query parameter.
"""

from typing import Any

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from src.schemas.auth import PasswordResetConfirm
from src.schemas.common import DbText, RequiredText
from src.schemas.ticket import Customer, ResolutionCreate, ResolutionNote, TicketImportRow


def _messages(exc_info: pytest.ExceptionInfo[ValidationError]) -> list[str]:
    return [error["msg"] for error in exc_info.value.errors()]


@pytest.mark.parametrize("text_type", [DbText, RequiredText, Customer, ResolutionNote])
def test_every_text_type_rejects_nul_without_relying_on_request_model(text_type: Any) -> None:
    with pytest.raises(ValidationError) as exc_info:
        TypeAdapter(text_type).validate_python("Ac\x00me")

    assert _messages(exc_info) == ["Value error, must not contain a NUL character"]


def test_a_plain_model_using_db_text_rejects_nul() -> None:
    class Plain(BaseModel):
        name: DbText

    with pytest.raises(ValidationError):
        Plain(name="a\x00")


@pytest.mark.parametrize("blank", ["", "   ", "\t\n", "\x1f", "\x1c\x1d\x1e"])
def test_required_text_rejects_whitespace_only_values_as_blank(blank: str) -> None:
    with pytest.raises(ValidationError) as exc_info:
        TypeAdapter(RequiredText).validate_python(blank)

    assert _messages(exc_info) == ["Value error, must not be blank"]


def test_required_text_strips_before_counting_the_length() -> None:
    # The limit counts the text that is stored, not the padding around it.
    adapter = TypeAdapter(Customer)

    assert adapter.validate_python("  " + "a" * 30 + "  ") == "a" * 30
    with pytest.raises(ValidationError) as exc_info:
        adapter.validate_python("a" * 31)
    assert _messages(exc_info) == ["String should have at most 30 characters"]


def test_a_blank_customer_in_an_import_row_gets_a_plain_english_reason() -> None:
    with pytest.raises(ValidationError) as exc_info:
        TicketImportRow(ticket_id="123456789", customer="\x1f", priority="low", status="new", hours=1)

    assert _messages(exc_info) == ["Value error, must not be blank"]


def test_length_limits_on_db_text_keep_the_standard_message() -> None:
    with pytest.raises(ValidationError) as code_too_long:
        PasswordResetConfirm(code="a" * 201, new_password="password123")
    with pytest.raises(ValidationError) as code_empty:
        PasswordResetConfirm(code="", new_password="password123")
    with pytest.raises(ValidationError) as note_too_long:
        ResolutionCreate(decision="rejected", note="a" * 2001)

    assert _messages(code_too_long) == ["String should have at most 200 characters"]
    assert _messages(code_empty) == ["String should have at least 1 character"]
    assert _messages(note_too_long) == ["String should have at most 2000 characters"]

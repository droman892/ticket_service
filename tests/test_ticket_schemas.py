import pytest
from pydantic import ValidationError

from src.schemas.ticket import TicketCreate, TicketUpdate


@pytest.mark.parametrize("field_name", ["customer", "priority", "status", "hours"])
def test_explicit_null_is_rejected_for_non_nullable_fields(field_name: str) -> None:
    with pytest.raises(ValidationError):
        TicketUpdate(**{field_name: None})


def test_omitting_a_field_is_fine() -> None:
    TicketUpdate()  # does not raise


def test_explicit_null_is_allowed_for_assigned_agent_id() -> None:
    update = TicketUpdate(assigned_agent_id=None)

    assert "assigned_agent_id" in update.model_fields_set
    assert update.assigned_agent_id is None


@pytest.mark.parametrize("bad_ticket_id", ["12345", "1234567890", "12345678a", "", "١٢٣٤٥٦٧٨٩"])
def test_ticket_id_must_be_nine_ascii_digits_with_a_plain_english_error(bad_ticket_id: str) -> None:
    """The last case is nine Arabic-Indic digits, which str.isdigit() alone
    would accept."""
    with pytest.raises(ValidationError) as exc_info:
        TicketCreate(ticket_id=bad_ticket_id, customer="Acme", priority="low", hours=1)

    assert exc_info.value.errors()[0]["msg"] == "Value error, must be exactly 9 digits"

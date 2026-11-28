import pytest
from pydantic import ValidationError

from src.models import Status
from src.schemas.ticket import ResolutionCreate, TicketCreate, TicketImportRow, TicketUpdate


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


CREATE_FIELDS = {"ticket_id": "123456789", "customer": "Acme", "priority": "low", "hours": 1}


def test_a_new_ticket_defaults_to_new() -> None:
    assert TicketCreate(**CREATE_FIELDS).status is Status.NEW


@pytest.mark.parametrize("status", [s.value for s in Status if s is not Status.NEW])
def test_a_new_ticket_cannot_start_in_any_other_status(status: str) -> None:
    with pytest.raises(ValidationError) as exc_info:
        TicketCreate(**CREATE_FIELDS, status=status)

    assert exc_info.value.errors()[0]["loc"] == ("status",)
    assert exc_info.value.errors()[0]["msg"] == "Value error, a new ticket must start as new"


@pytest.mark.parametrize("status", [s.value for s in Status])
def test_an_import_row_accepts_any_valid_status(status: str) -> None:
    """Whether the status is allowed depends on the stored ticket, so the
    lifecycle rules check it, not the schema."""
    assert TicketImportRow(**CREATE_FIELDS, status=status).status.value == status


def test_an_import_row_still_requires_a_status() -> None:
    with pytest.raises(ValidationError):
        TicketImportRow(**CREATE_FIELDS)


def test_accepting_needs_no_note() -> None:
    assert ResolutionCreate(decision="accepted").note is None


@pytest.mark.parametrize("note", [None, "", "   "])
def test_rejecting_requires_a_real_note(note: str | None) -> None:
    with pytest.raises(ValidationError) as exc_info:
        ResolutionCreate(decision="rejected", note=note)

    assert exc_info.value.errors()[0]["loc"] == ("note",)


def test_rejecting_with_a_note_strips_it() -> None:
    assert ResolutionCreate(decision="rejected", note="  still broken  ").note == "still broken"


def test_an_unknown_decision_reports_only_that_error() -> None:
    with pytest.raises(ValidationError) as exc_info:
        ResolutionCreate(decision="maybe")

    assert [e["loc"] for e in exc_info.value.errors()] == [("decision",)]

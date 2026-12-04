from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import Priority, Role, Status, Ticket, User
from src.services import ticket_import_service
from src.services.ticket_import_service import ImportConflictError, MalformedCsvError, import_tickets_csv

HEADER = "ticket_id,customer,priority,status,hours\n"


def _csv(*rows: str) -> bytes:
    return (HEADER + "\n".join(rows)).encode("utf-8")


async def test_valid_rows_are_all_inserted(db_session: AsyncSession) -> None:
    content = _csv(
        "111111111,Acme,low,new,1.5",
        "222222222,Globex,high,new,4.0",
    )

    result = await import_tickets_csv(db_session, content)

    assert result.total == 2
    assert result.inserted == 2
    assert result.skipped == 0
    assert result.errors == []


async def test_invalid_row_is_reported_and_others_still_import(db_session: AsyncSession) -> None:
    content = _csv(
        "111111111,Acme,low,new,1.5",
        "not-nine-digits,Globex,high,new,1.0",
        "333333333,Initech,medium,new,2.0",
    )

    result = await import_tickets_csv(db_session, content)

    assert result.total == 3
    assert result.inserted == 2
    assert result.skipped == 1
    # Spreadsheet row: header is row 1, so the 2nd data row is row 3.
    assert result.errors[0].row_number == 3
    assert result.errors[0].ticket_id == "not-nine-digits"
    assert result.errors[0].reason == "ticket_id: must be exactly 9 digits"


async def test_duplicate_ticket_id_within_the_file_is_reported_on_the_second_occurrence(
    db_session: AsyncSession,
) -> None:
    content = _csv(
        "111111111,Acme,low,new,1.5",
        "111111111,Acme,low,new,2.0",
    )

    result = await import_tickets_csv(db_session, content)

    assert result.inserted == 1
    assert result.skipped == 1
    assert result.errors[0].row_number == 3
    assert result.errors[0].reason == "duplicate ticket_id: already used on row 2"


async def test_ticket_id_already_in_the_db_is_skipped_and_not_overwritten(db_session: AsyncSession) -> None:
    await import_tickets_csv(db_session, _csv("111111111,Original,low,new,1.5"))

    result = await import_tickets_csv(db_session, _csv("111111111,Different,high,closed,4.0"))

    assert result.inserted == 0
    assert result.skipped == 1
    assert "already exists" in result.errors[0].reason


async def test_hours_off_step_is_reported(db_session: AsyncSession) -> None:
    result = await import_tickets_csv(db_session, _csv("111111111,Acme,low,new,1.3"))

    assert result.inserted == 0
    assert result.skipped == 1


async def test_malformed_headers_raise_before_any_row_is_processed(db_session: AsyncSession) -> None:
    content = b"wrong,columns,entirely\nfoo,bar,baz\n"

    with pytest.raises(MalformedCsvError):
        await import_tickets_csv(db_session, content)


async def test_non_utf8_content_raises_malformed_csv_error(db_session: AsyncSession) -> None:
    content = "111111111,Ación,low,new,1.5".encode("latin-1")  # non-UTF-8 byte sequence
    content = HEADER.encode("utf-8") + content

    with pytest.raises(MalformedCsvError):
        await import_tickets_csv(db_session, content)


async def test_empty_file_with_only_a_header_imports_nothing(db_session: AsyncSession) -> None:
    result = await import_tickets_csv(db_session, HEADER.encode("utf-8"))

    assert result.total == 0
    assert result.inserted == 0
    assert result.errors == []


async def test_row_number_counts_records_so_a_multi_line_value_does_not_shift_it(db_session: AsyncSession) -> None:
    content = _csv(
        '111111111,"Acme\nNorth",low,new,1.5',
        "bad-id,Globex,high,new,1.0",
    )

    result = await import_tickets_csv(db_session, content)

    # The first record spans two physical lines but is still spreadsheet
    # row 2, so the bad record is row 3 (not line 4 of the file).
    assert result.errors[0].row_number == 3


# The two tests below make the insert fail at commit the way a concurrent
# request would, by adding a conflicting row to the same transaction just
# after the existence check. The rollback before each retry removes that
# row too, so every attempt meets a fresh clash.


def _clash_after_each_check(
    monkeypatch: pytest.MonkeyPatch, make_conflict: Callable[[AsyncSession], object]
) -> list[int]:
    attempts: list[int] = []
    real_apply_rows = ticket_import_service._apply_rows

    async def apply_rows_then_clash(session: AsyncSession, *args: Any) -> Any:
        result = await real_apply_rows(session, *args)
        attempts.append(1)
        # Not flushed here, so the clash surfaces at the service's commit,
        # where a real concurrent insert would surface.
        session.add(make_conflict(session))
        return result

    monkeypatch.setattr(ticket_import_service, "_apply_rows", apply_rows_then_clash)
    return attempts


async def test_a_ticket_id_clash_on_every_attempt_gives_up_after_three_without_writing_anything(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    def concurrent_ticket(session: AsyncSession) -> Ticket:
        return Ticket(
            ticket_id="111111111", customer="Other", priority=Priority.LOW, status=Status.NEW, hours=Decimal("1.0")
        )

    attempts = _clash_after_each_check(monkeypatch, concurrent_ticket)

    with pytest.raises(ImportConflictError):
        await import_tickets_csv(db_session, _csv("111111111,Acme,low,new,1.5", "222222222,Globex,high,new,4.0"))

    assert len(attempts) == 3
    # All or nothing, so the row without a clash was not kept either.
    stored = await db_session.scalars(select(Ticket.ticket_id))
    assert stored.all() == []


async def test_a_violation_of_any_other_constraint_is_raised_not_retried(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only a ticket_id clash means "another request got there first". Any
    # other constraint is a real fault, and retrying or reporting it as a
    # 409 would hide it.
    db_session.add(User(username="taken", email="taken@example.com", password_hash="x", role=Role.AGENT))
    await db_session.commit()

    def duplicate_user(session: AsyncSession) -> User:
        return User(username="taken", email="other@example.com", password_hash="x", role=Role.AGENT)

    attempts = _clash_after_each_check(monkeypatch, duplicate_user)

    with pytest.raises(IntegrityError):
        await import_tickets_csv(db_session, _csv("111111111,Acme,low,new,1.5"))

    assert len(attempts) == 1

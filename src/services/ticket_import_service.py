import csv
import io

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Status, Ticket
from ..repositories import ticket_repository
from ..schemas.ticket import TicketImportRow
from ..schemas.ticket_import import ImportMode, ImportResult, ImportRowError
from .ticket_lifecycle import LifecycleError, check_status_change, ensure_editable

REQUIRED_COLUMNS = {"ticket_id", "customer", "priority", "status", "hours"}


class MalformedCsvError(Exception):
    pass


def _summarize_validation_error(exc: ValidationError) -> str:
    parts = [
        f"{'.'.join(str(loc) for loc in err['loc'])}: {err['msg'].removeprefix('Value error, ')}"
        for err in exc.errors()
    ]
    return "; ".join(parts)


async def import_tickets_csv(session: AsyncSession, content: bytes, mode: ImportMode = "create") -> ImportResult:
    try:
        # utf-8-sig drops the byte-order mark Excel writes at the start of
        # a "CSV UTF-8" file. Plain utf-8 keeps it as part of the first
        # header name, and a valid file then fails the header check.
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise MalformedCsvError("File is not valid UTF-8 text")
    if "\x00" in text:
        # PostgreSQL text can't hold NUL. A real CSV never contains one,
        # so it means a binary file renamed to .csv.
        raise MalformedCsvError("File contains a NUL byte")

    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None or set(reader.fieldnames) != REQUIRED_COLUMNS:
        raise MalformedCsvError(
            f"CSV header must be exactly: {', '.join(sorted(REQUIRED_COLUMNS))}"
        )

    rows = list(reader)

    # Pass 1: validate every row's fields against the same rules POST
    # /tickets uses, without touching the DB yet. status is required here
    # (unlike POST /tickets, it never defaults), since the header check
    # above guarantees the column exists and an empty/bad value should be
    # reported, not silently replaced. Whether a valid status is allowed
    # depends on the stored ticket, so that is checked in pass 2.
    validated: dict[int, TicketImportRow] = {}
    errors: list[ImportRowError] = []
    # row_number is the spreadsheet row, with the header as row 1, so it
    # matches what an admin sees when opening the file in Excel. It counts
    # records rather than physical lines, so a quoted value that spans
    # several lines still maps to one row, as it does in a spreadsheet.
    for row_number, row in enumerate(rows, start=2):
        raw_ticket_id = (row.get("ticket_id") or "").strip()
        shape_error = _column_count_error(row, len(reader.fieldnames))
        if shape_error is not None:
            errors.append(ImportRowError(row_number=row_number, ticket_id=raw_ticket_id, reason=shape_error))
            continue
        try:
            validated[row_number] = TicketImportRow(
                ticket_id=row.get("ticket_id", ""),
                customer=row.get("customer", ""),
                priority=row.get("priority", ""),
                status=row.get("status", ""),
                hours=row.get("hours", ""),
            )
        except ValidationError as exc:
            errors.append(
                ImportRowError(row_number=row_number, ticket_id=raw_ticket_id, reason=_summarize_validation_error(exc))
            )

    # One bulk query for every ticket the file mentions, instead of one
    # query per row.
    # Locked in update mode, which changes these rows, so a concurrent
    # PATCH can't slip in between the lifecycle check and the write.
    existing = await ticket_repository.get_many_by_ticket_id(
        session, [row.ticket_id for row in validated.values()], for_update=mode == "update"
    )

    # Pass 2: apply the conflict and lifecycle rules in file order. The
    # first row for a ticket_id is the one used, and later rows for it are
    # skipped and name that row, so the admin can see which one won.
    first_row_for: dict[str, int] = {}
    to_insert: list[Ticket] = []
    updated = 0
    for row_number, data in validated.items():
        reason: str | None = None
        if data.ticket_id in first_row_for:
            reason = f"duplicate ticket_id: already used on row {first_row_for[data.ticket_id]}"
        elif data.ticket_id not in existing:
            if data.status is not Status.NEW:
                reason = f"a new ticket must start as new, not {data.status.value}"
            else:
                to_insert.append(_new_ticket(data))
        elif mode == "create":
            reason = "duplicate ticket_id: already exists (use mode=update to change it)"
        else:
            reason = _apply_update(existing[data.ticket_id], data)
            if reason is None:
                updated += 1

        if reason is None:
            first_row_for[data.ticket_id] = row_number
        else:
            # A skipped row doesn't claim its ticket_id, so a later valid
            # row for the same ticket can still be used.
            errors.append(ImportRowError(row_number=row_number, ticket_id=data.ticket_id, reason=reason))

    # One transaction for the whole batch: if something unexpected fails
    # here (a DB error, not a row-validation failure — those were already
    # filtered out above), everything rolls back together rather than
    # leaving a partial import (NFR: reliability/error handling).
    session.add_all(to_insert)
    await session.commit()

    errors.sort(key=lambda e: e.row_number)
    return ImportResult(
        total=len(rows), inserted=len(to_insert), updated=updated, skipped=len(errors), errors=errors
    )


def _column_count_error(row: dict[str | None, object], expected: int) -> str | None:
    """DictReader doesn't reject a row with the wrong number of values. It
    puts extra values in a list under the key None and fills missing ones
    with None. An unquoted comma ("Acme, Inc") is the usual cause, and it
    shifts every later field, so the row must be reported, not guessed at."""
    extra = row.get(None)
    if isinstance(extra, list):
        return f"row has {expected + len(extra)} values but the header has {expected} columns"
    missing = sum(1 for key, value in row.items() if key is not None and value is None)
    if missing:
        return f"row has {expected - missing} values but the header has {expected} columns"
    return None


def _new_ticket(data: TicketImportRow) -> Ticket:
    return Ticket(
        ticket_id=data.ticket_id,
        customer=data.customer,
        priority=data.priority,
        status=data.status,
        hours=data.hours,
    )


def _apply_update(ticket: Ticket, data: TicketImportRow) -> str | None:
    """Overwrites the stored ticket with the row, if the lifecycle allows
    it. Returns the reason the row was skipped, or None if it was applied.
    assigned_agent_id isn't a CSV column, so the stored one is kept."""
    try:
        ensure_editable(ticket)
        check_status_change(ticket.status, data.status, has_agent=ticket.assigned_agent_id is not None)
    except LifecycleError as exc:
        return str(exc)
    ticket.customer = data.customer
    ticket.priority = data.priority
    ticket.status = data.status
    ticket.hours = data.hours
    return None

from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ..models import Priority, ResolutionDecision, Status
from .common import NOT_BLANK, NUL_FREE, DbId, RequestModel

MIN_HOURS = Decimal("0.5")
MAX_HOURS = Decimal(40)
# The column is Numeric(4, 1), so a valid value needs at most 3 digits
# ("40.0"). The cap leaves room for trailing zeros such as "2.50" or
# "40.000000" and still bounds the exact check below to a few digits.
MAX_HOURS_DIGITS = 8


# The exact checks below see the value only after parsing. A JSON number is
# parsed as a binary float first, so 2.4999999999999999999 arrives as 2.5
# and is accepted. The never-round guarantee covers string input, which is
# also what CSV rows and query parameters carry.
def _half_hour_step(value: Decimal) -> Decimal:
    # The digit count is checked first because converting a Decimal to a
    # Fraction costs time quadratic in its length, and 1.000...0001 with a
    # million digits passes the range check and would block the event loop
    # for over a minute. Counting the digits is linear and cheap.
    if len(value.as_tuple().digits) > MAX_HOURS_DIGITS:
        raise ValueError(f"hours must have at most {MAX_HOURS_DIGITS} digits")
    # Fraction, not Decimal arithmetic. Decimal rounds to the context
    # precision, so a value just off a step could double to a whole number
    # and pass, then be silently stored rounded. Fraction is exact. The range
    # check runs first, so a huge exponent never gets this far.
    if (Fraction(value) * 2).denominator != 1:
        raise ValueError("hours must be in increments of 0.5")
    return value


# Shared by the create/update bodies, the CSV rows and the GET /tickets
# hours filter. Bounding the filter matters as much as the bodies: a finite
# Decimal such as 1e1000000 passes Pydantic but cannot be encoded as a
# PostgreSQL numeric, so an unbounded filter fails in the driver as a 500.
# The digit cap lives in the validator rather than in Field(max_digits=...),
# because Pydantic counts digits after rounding to 28 significant digits. It
# rejects 1.00000001 but accepts 1.000...0001 with a thousand zeros.
Hours = Annotated[Decimal, Field(ge=MIN_HOURS, le=MAX_HOURS), AfterValidator(_half_hour_step)]

# max_length sits inside the type, before the validator, so that it still
# applies to the string when the field is `Customer | None` and reports
# "characters" on update the same as on create (see src/schemas/common.py).
Customer = Annotated[str, StringConstraints(max_length=30), NOT_BLANK]
ResolutionNote = Annotated[str, StringConstraints(max_length=2000), NUL_FREE]

SortField = Literal[
    "ticket_id", "customer", "priority", "status", "hours", "assigned_agent_id", "created_at", "updated_at"
]
SortOrder = Literal["asc", "desc"]


class _TicketFields(RequestModel):
    """Field rules shared by POST /tickets and every CSV import row, kept in
    one place (requirements.md, maintainability NFR). status is declared by
    each subclass, because the two allow different values."""

    ticket_id: str
    customer: Customer
    priority: Priority
    hours: Hours

    @field_validator("ticket_id")
    @classmethod
    def ticket_id_format(cls, v: str) -> str:
        # A validator rather than Field(pattern=...) so the error reads in
        # plain English instead of quoting the regex at the caller.
        # isascii() matters: str.isdigit() also accepts digits from other
        # scripts, such as Arabic-Indic numerals.
        if not (len(v) == 9 and v.isascii() and v.isdigit()):
            raise ValueError("must be exactly 9 digits")
        return v


class TicketCreate(_TicketFields):
    # Optional so clients can leave it out, but every ticket starts as new
    # (requirements.md, "Ticket lifecycle"). Anything else is rejected
    # rather than silently replaced, so a client never gets a 201 for a
    # status it didn't get.
    status: Status = Status.NEW
    assigned_agent_id: DbId | None = None

    @field_validator("status")
    @classmethod
    def must_start_as_new(cls, v: Status) -> Status:
        if v is not Status.NEW:
            raise ValueError("a new ticket must start as new")
        return v


class TicketImportRow(_TicketFields):
    # Required and unrestricted here: in update mode a row can change an
    # existing ticket, so whether its status is allowed depends on the
    # stored ticket and is checked by the lifecycle rules, not the schema.
    status: Status


class ResolutionCreate(RequestModel):
    """Body of POST /tickets/{id}/resolution: the customer's verdict on a
    resolved ticket, recorded by its agent or an admin."""

    decision: ResolutionDecision
    # validate_default makes the check below run even when note is omitted.
    note: ResolutionNote | None = Field(default=None, validate_default=True)

    @field_validator("note")
    @classmethod
    def note_required_when_rejected(cls, v: str | None, info: ValidationInfo) -> str | None:
        v = (v or "").strip() or None
        # decision is absent from info.data if it failed its own validation,
        # in which case that error is reported and this check is moot.
        if info.data.get("decision") is ResolutionDecision.REJECTED and v is None:
            raise ValueError("a note is required when rejecting a resolution")
        return v


class TicketUpdate(RequestModel):
    """All fields optional (PATCH semantics). ticket_id is deliberately
    absent — it's the immutable external business identifier.

    assigned_agent_id uses model_fields_set (checked by callers, not here)
    to distinguish "omitted" from "explicitly set to null" (unassign) —
    a plain `is not None` check can't tell those apart."""

    customer: Customer | None = None
    priority: Priority | None = None
    status: Status | None = None
    hours: Hours | None = None
    assigned_agent_id: DbId | None = None

    @model_validator(mode="after")
    def reject_explicit_null_for_non_nullable_fields(self) -> "TicketUpdate":
        # Only assigned_agent_id has a meaningful null ("unassign"). For
        # the rest, None only ever means "field omitted" — but Optional[X]
        # can't stop a client from sending an explicit JSON null, which
        # would otherwise reach the DB's NOT NULL constraint as an
        # unhandled error instead of a clean 422.
        for field_name in ("customer", "priority", "status", "hours"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null")
        return self


class TicketResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    ticket_id: str
    customer: str
    priority: Priority
    status: Status
    hours: Decimal
    assigned_agent_id: int | None
    created_at: datetime
    updated_at: datetime


class TicketPage(BaseModel):
    items: list[TicketResponse]
    total: int
    page: int
    page_size: int


class TicketSummary(BaseModel):
    by_status: dict[str, int]
    by_priority: dict[str, int]
    by_customer: dict[str, int]

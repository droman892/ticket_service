import logging
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..models import Priority, Role, Status, Ticket, User
from ..repositories import ticket_repository
from ..schemas.common import DbId, DbIdPath, DbText
from ..schemas.errors import FieldConflict
from ..schemas.ticket import (
    Hours,
    ResolutionCreate,
    SortField,
    SortOrder,
    TicketCreate,
    TicketPage,
    TicketResponse,
    TicketSummary,
    TicketUpdate,
)
from ..schemas.ticket_import import ImportMode, ImportResult
from ..services.ticket_import_service import ImportConflictError, MalformedCsvError, import_tickets_csv
from ..services.ticket_lifecycle import AgentRequiredError, LifecycleError
from ..services.ticket_service import (
    DuplicateTicketIdError,
    InvalidAssignedAgentError,
    create_ticket,
    record_resolution,
    update_ticket,
)
from .body_limit import body_limit
from .deps import get_current_user, require_role
from .errors import CONFLICT_RESPONSE, ConflictError, validation_error
from .rate_limit import RATE_LIMITED_RESPONSE, RateLimits, enforce, get_rate_limits

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tickets", tags=["tickets"])

MAX_IMPORT_FILE_SIZE = 5 * 1024 * 1024  # 5 MB (requirements.md FR13)
IMPORT_SIZE_ERROR = "File exceeds the 5 MB limit"
# Room for the multipart boundaries and part headers around the file, so a
# file of exactly the limit is not refused by its framing. The route still
# enforces the exact limit on the file itself.
_MULTIPART_OVERHEAD = 64 * 1024

# requirements.md FR12.
MAX_PAGE_SIZE = 100
# OFFSET is a BIGINT, and (page - 1) * page_size must fit in it, so this is
# the largest page that can be asked for at the maximum page size. Derived
# from MAX_PAGE_SIZE so raising that limit cannot reopen the overflow.
MAX_PAGE = (2**63 - 1) // MAX_PAGE_SIZE

# A text filter compared against a text column. DbText rejects NUL, and
# reject_nul_in_url also checks every query value, including ones typed as
# a plain `str`.
TextFilter = Annotated[DbText | None, Query()]


@router.post("", response_model=TicketResponse, status_code=status.HTTP_201_CREATED, responses=CONFLICT_RESPONSE)
async def create(
    body: TicketCreate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Ticket:
    if (
        current_user.role is Role.AGENT
        and body.assigned_agent_id is not None
        and body.assigned_agent_id != current_user.id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Agents can only assign a new ticket to themselves",
        )

    try:
        return await create_ticket(session, body)
    except DuplicateTicketIdError as exc:
        # existing_id is safe to return: every logged-in user can already
        # list all tickets, so it reveals nothing the caller couldn't see.
        raise ConflictError(
            "ticket_id already exists",
            [FieldConflict(field="ticket_id", value=exc.ticket_id, existing_id=exc.existing_id)],
        ) from None
    except InvalidAssignedAgentError as exc:
        raise validation_error("body", "assigned_agent_id", str(exc)) from None


@router.post("/import", response_model=ImportResult, responses={**CONFLICT_RESPONSE, **RATE_LIMITED_RESPONSE})
@body_limit(MAX_IMPORT_FILE_SIZE + _MULTIPART_OVERHEAD, IMPORT_SIZE_ERROR)
async def import_csv(
    file: UploadFile = File(...),
    mode: ImportMode = Query(default="create"),
    current_user: User = Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
    limits: RateLimits = Depends(get_rate_limits),
) -> ImportResult:
    # Keyed on the admin, so it can only run after the role check. The
    # upload has been received by then (the body limit caps it), but the
    # parse, the validation and the database work have not started.
    enforce(limits.import_user, str(current_user.id))
    # By the time this runs, the multipart parser has already received the
    # whole body, so this check alone would not stop a huge upload. The
    # server-side cap is the @body_limit above, which BodySizeLimit
    # (src/api/body_limit.py) enforces before the body is read. This check is
    # the exact limit on the file itself, without the multipart framing.
    content = await file.read(MAX_IMPORT_FILE_SIZE + 1)
    if len(content) > MAX_IMPORT_FILE_SIZE:
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=IMPORT_SIZE_ERROR)

    try:
        result = await import_tickets_csv(session, content, mode)
    except MalformedCsvError as exc:
        raise validation_error("file", "file", str(exc)) from None
    except ImportConflictError:
        raise ConflictError(
            "Other requests created tickets from this file during the import. Nothing was imported, so retry it.", []
        ) from None

    # The counts go to the log as well as the response, so an import can be
    # audited later without its response body (requirements.md §4,
    # Observability). Row errors are left out because they quote values
    # from the file.
    logger.info(
        "CSV import finished",
        extra={
            "mode": mode,
            "total": result.total,
            "inserted": result.inserted,
            "updated": result.updated,
            "skipped": result.skipped,
        },
    )
    return result


@router.get("/summary", response_model=TicketSummary)
async def summary(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> TicketSummary:
    # Registered before /{ticket_id}: routes match in registration order,
    # and an unqualified /{ticket_id} would otherwise capture "/summary"
    # first and fail trying to parse "summary" as an int.
    by_status, by_priority, by_customer = await ticket_repository.get_summary(session)
    return TicketSummary(by_status=by_status, by_priority=by_priority, by_customer=by_customer)


@router.get("", response_model=TicketPage)
async def list_tickets(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    ticket_id: TextFilter = None,
    customer: TextFilter = None,
    priority: Priority | None = Query(default=None),
    status_: Status | None = Query(default=None, alias="status"),
    hours: Annotated[Hours | None, Query()] = None,
    assigned_agent_id: Annotated[DbId | None, Query()] = None,
    sort: SortField = Query(default="created_at"),
    order: SortOrder = Query(default="desc"),
    page: int = Query(default=1, ge=1, le=MAX_PAGE),
    page_size: int = Query(default=30, ge=1, le=MAX_PAGE_SIZE),
) -> TicketPage:
    items, total = await ticket_repository.list_tickets(
        session,
        ticket_id=ticket_id,
        customer=customer,
        priority=priority,
        status=status_,
        hours=hours,
        assigned_agent_id=assigned_agent_id,
        sort=sort,
        order=order,
        page=page,
        page_size=page_size,
    )
    return TicketPage(
        items=[TicketResponse.model_validate(t) for t in items], total=total, page=page, page_size=page_size
    )


@router.get("/{ticket_id}", response_model=TicketResponse)
async def get(
    ticket_id: DbIdPath,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Ticket:
    ticket = await ticket_repository.get_by_id(session, ticket_id)
    if ticket is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    return ticket


@router.patch("/{ticket_id}", response_model=TicketResponse, responses=CONFLICT_RESPONSE)
async def update(
    ticket_id: DbIdPath,
    body: TicketUpdate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Ticket:
    ticket = await _get_ticket_to_edit(session, ticket_id, current_user)
    if current_user.role is Role.AGENT and "assigned_agent_id" in body.model_fields_set:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only an admin can reassign a ticket",
        )

    try:
        return await update_ticket(session, ticket, body)
    except LifecycleError as exc:
        raise _lifecycle_conflict(exc, ticket) from None
    except InvalidAssignedAgentError as exc:
        raise validation_error("body", "assigned_agent_id", str(exc)) from None


@router.post("/{ticket_id}/resolution", response_model=TicketResponse, responses=CONFLICT_RESPONSE)
async def resolve(
    ticket_id: DbIdPath,
    body: ResolutionCreate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Ticket:
    """Records the customer's accept/reject on a resolved ticket. Accept
    closes it, reject (which needs a note) sends it back to in_progress."""
    ticket = await _get_ticket_to_edit(session, ticket_id, current_user)
    try:
        return await record_resolution(session, ticket, body, current_user)
    except LifecycleError as exc:
        raise _lifecycle_conflict(exc, ticket) from None


async def _get_ticket_to_edit(session: AsyncSession, ticket_id: int, current_user: User) -> Ticket:
    """404 if it doesn't exist, 403 if an agent doesn't own it. Admins may
    edit any ticket. The row stays locked until the request commits, so the
    ownership and lifecycle checks still hold when the change is written."""
    ticket = await ticket_repository.get_by_id_for_update(session, ticket_id)
    if ticket is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    if current_user.role is Role.AGENT and ticket.assigned_agent_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not permitted")
    return ticket


def _lifecycle_conflict(exc: LifecycleError, ticket: Ticket) -> ConflictError:
    # The service raises before changing anything, so ticket still holds
    # the stored values the request conflicted with.
    if isinstance(exc, AgentRequiredError):
        conflict = FieldConflict(field="assigned_agent_id", value="null", existing_id=ticket.id)
    else:
        conflict = FieldConflict(field="status", value=ticket.status.value, existing_id=ticket.id)
    return ConflictError(str(exc), [conflict])

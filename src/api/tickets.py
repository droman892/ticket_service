from decimal import Decimal

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..models import Priority, Role, Status, Ticket, User
from ..repositories import ticket_repository
from ..schemas.ticket import (
    SortField,
    SortOrder,
    TicketCreate,
    TicketPage,
    TicketResponse,
    TicketSummary,
    TicketUpdate,
)
from ..schemas.ticket_import import ImportResult
from ..services.ticket_import_service import MalformedCsvError, import_tickets_csv
from ..services.ticket_lifecycle import TicketNotEditableError
from ..services.ticket_service import DuplicateTicketIdError, InvalidAssignedAgentError, create_ticket, update_ticket
from ..schemas.errors import FieldConflict
from .deps import get_current_user, require_role
from .errors import CONFLICT_RESPONSE, ConflictError, validation_error

router = APIRouter(prefix="/tickets", tags=["tickets"])

MAX_IMPORT_FILE_SIZE = 5 * 1024 * 1024  # 5 MB (requirements.md FR13)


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
        )
    except InvalidAssignedAgentError as exc:
        raise validation_error("body", "assigned_agent_id", str(exc))


@router.post("/import", response_model=ImportResult)
async def import_csv(
    file: UploadFile = File(...),
    current_user: User = Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> ImportResult:
    content = await file.read()
    if len(content) > MAX_IMPORT_FILE_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="File exceeds the 5 MB limit",
        )

    try:
        return await import_tickets_csv(session, content)
    except MalformedCsvError as exc:
        raise validation_error("file", "file", str(exc))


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
    ticket_id: str | None = Query(default=None),
    customer: str | None = Query(default=None),
    priority: Priority | None = Query(default=None),
    status_: Status | None = Query(default=None, alias="status"),
    hours: Decimal | None = Query(default=None),
    assigned_agent_id: int | None = Query(default=None),
    sort: SortField = Query(default="created_at"),
    order: SortOrder = Query(default="desc"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=100),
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
    ticket_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Ticket:
    ticket = await ticket_repository.get_by_id(session, ticket_id)
    if ticket is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    return ticket


@router.patch("/{ticket_id}", response_model=TicketResponse, responses=CONFLICT_RESPONSE)
async def update(
    ticket_id: int,
    body: TicketUpdate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Ticket:
    ticket = await ticket_repository.get_by_id(session, ticket_id)
    if ticket is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    if current_user.role is Role.AGENT:
        if ticket.assigned_agent_id != current_user.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not permitted")
        if "assigned_agent_id" in body.model_fields_set:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only an admin can reassign a ticket",
            )

    try:
        return await update_ticket(session, ticket, body)
    except TicketNotEditableError:
        raise ConflictError(
            "Ticket is closed and cannot be edited",
            [FieldConflict(field="status", value=ticket.status.value, existing_id=ticket.id)],
        )
    except InvalidAssignedAgentError as exc:
        raise validation_error("body", "assigned_agent_id", str(exc))

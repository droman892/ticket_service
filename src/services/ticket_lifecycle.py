"""The ticket lifecycle rules (requirements.md, "Ticket lifecycle").

    new -> open -> {in_progress, awaiting_customer, on_hold} -> resolved
                                       ^                           |
                                       |       rejected            |  accepted
                                       +------ (with a note) ------+-----------> closed

The three working statuses can move between each other in any order. A
resolved ticket leaves that status only through an accept/reject decision,
never through an ordinary status update, so every decision is recorded with
who made it and why. Closed is terminal and fully immutable.

Everything here is pure (no database access), so PATCH, the CSV import and
the resolution endpoint all share one set of rules.
"""

from ..models import ResolutionDecision, Status, Ticket

WORKING_STATUSES = frozenset({Status.IN_PROGRESS, Status.AWAITING_CUSTOMER, Status.ON_HOLD})

# Moves an ordinary status update (PATCH or import) may make. Resolved and
# closed have none, on purpose. See the module docstring.
_ALLOWED_MOVES: dict[Status, frozenset[Status]] = {
    Status.NEW: frozenset({Status.OPEN}),
    Status.OPEN: WORKING_STATUSES,
    **{status: (WORKING_STATUSES - {status}) | {Status.RESOLVED} for status in WORKING_STATUSES},
    Status.RESOLVED: frozenset(),
    Status.CLOSED: frozenset(),
}

_STATUS_AFTER_DECISION = {
    ResolutionDecision.ACCEPTED: Status.CLOSED,
    # The fix didn't work, so the agent resumes work on it.
    ResolutionDecision.REJECTED: Status.IN_PROGRESS,
}


class LifecycleError(Exception):
    """Base for every lifecycle rule violation. str(exc) is a plain-English
    reason, used both as a 409's detail and as a skipped import row's reason."""


class TicketNotEditableError(LifecycleError):
    def __init__(self) -> None:
        super().__init__("Ticket is closed and cannot be edited")


class InvalidTransitionError(LifecycleError):
    pass


class AgentRequiredError(LifecycleError):
    pass


class NotResolvedError(LifecycleError):
    def __init__(self) -> None:
        super().__init__("Only a resolved ticket can be accepted or rejected")


def allowed_moves(current: Status) -> frozenset[Status]:
    return _ALLOWED_MOVES[current]


def ensure_editable(ticket: Ticket) -> None:
    """Closed is 100% immutable, for every field, for everyone."""
    if ticket.status is Status.CLOSED:
        raise TicketNotEditableError()


def check_status_change(current: Status, requested: Status, *, has_agent: bool) -> None:
    """Raises if an ordinary update may not move a ticket from current to
    requested. Sending the current status again is allowed and changes
    nothing, so a client can resend a whole ticket to edit one field.

    has_agent is whether the ticket will have an assigned agent after the
    update, because only a new ticket may be unassigned."""
    if requested is current:
        return
    if current is Status.CLOSED:
        raise TicketNotEditableError()
    if current is Status.RESOLVED:
        raise InvalidTransitionError(
            "A resolved ticket changes status only when its resolution is accepted or rejected"
        )
    if requested not in _ALLOWED_MOVES[current]:
        raise InvalidTransitionError(f"Status cannot change from {current.value} to {requested.value}")
    check_assignment(requested, has_agent=has_agent)


def check_assignment(status: Status, *, has_agent: bool) -> None:
    """Every status after new means an agent has claimed the ticket."""
    if status is not Status.NEW and not has_agent:
        raise AgentRequiredError(f"A ticket must have an assigned agent to be {status.value}")


def status_after_decision(ticket: Ticket, decision: ResolutionDecision) -> Status:
    ensure_editable(ticket)
    if ticket.status is not Status.RESOLVED:
        raise NotResolvedError()
    return _STATUS_AFTER_DECISION[decision]

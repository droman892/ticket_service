import pytest

from src.models import Priority, ResolutionDecision, Status, Ticket
from src.services.ticket_lifecycle import (
    WORKING_STATUSES,
    AgentRequiredError,
    InvalidTransitionError,
    NotResolvedError,
    TicketNotEditableError,
    check_assignment,
    check_status_change,
    ensure_editable,
    status_after_decision,
)

# Every move an ordinary update (PATCH or import) may make. Anything not
# listed here, apart from keeping the same status, must be rejected.
ALLOWED = {
    (Status.NEW, Status.OPEN),
    *((Status.OPEN, working) for working in WORKING_STATUSES),
    *((a, b) for a in WORKING_STATUSES for b in WORKING_STATUSES if a is not b),
    *((working, Status.RESOLVED) for working in WORKING_STATUSES),
}
ALL_PAIRS = [(a, b) for a in Status for b in Status if a is not b]


def _ticket(status: Status) -> Ticket:
    return Ticket(ticket_id="123456789", customer="Acme", priority=Priority.LOW, status=status, hours=1)


@pytest.mark.parametrize("current, requested", sorted(ALLOWED, key=str))
def test_allowed_moves(current: Status, requested: Status) -> None:
    check_status_change(current, requested, has_agent=True)  # does not raise


@pytest.mark.parametrize("current, requested", [p for p in ALL_PAIRS if p not in ALLOWED])
def test_every_other_move_is_rejected(current: Status, requested: Status) -> None:
    with pytest.raises((InvalidTransitionError, TicketNotEditableError)):
        check_status_change(current, requested, has_agent=True)


@pytest.mark.parametrize("status", list(Status))
def test_keeping_the_same_status_is_always_allowed(status: Status) -> None:
    check_status_change(status, status, has_agent=False)  # does not raise


def test_resolved_cannot_be_closed_by_an_ordinary_update() -> None:
    with pytest.raises(InvalidTransitionError, match="accepted or rejected"):
        check_status_change(Status.RESOLVED, Status.CLOSED, has_agent=True)


def test_moving_to_open_requires_an_agent() -> None:
    with pytest.raises(AgentRequiredError):
        check_status_change(Status.NEW, Status.OPEN, has_agent=False)


def test_only_a_new_ticket_may_be_unassigned() -> None:
    check_assignment(Status.NEW, has_agent=False)  # does not raise
    with pytest.raises(AgentRequiredError):
        check_assignment(Status.IN_PROGRESS, has_agent=False)


@pytest.mark.parametrize("status", [s for s in Status if s is not Status.CLOSED])
def test_every_status_but_closed_is_editable(status: Status) -> None:
    ensure_editable(_ticket(status))  # does not raise


def test_closed_ticket_is_not_editable() -> None:
    with pytest.raises(TicketNotEditableError):
        ensure_editable(_ticket(Status.CLOSED))


def test_accepting_closes_and_rejecting_resumes_work() -> None:
    assert status_after_decision(_ticket(Status.RESOLVED), ResolutionDecision.ACCEPTED) is Status.CLOSED
    assert status_after_decision(_ticket(Status.RESOLVED), ResolutionDecision.REJECTED) is Status.IN_PROGRESS


@pytest.mark.parametrize("status", [s for s in Status if s not in (Status.RESOLVED, Status.CLOSED)])
def test_only_a_resolved_ticket_takes_a_decision(status: Status) -> None:
    with pytest.raises(NotResolvedError):
        status_after_decision(_ticket(status), ResolutionDecision.ACCEPTED)


def test_a_closed_ticket_takes_no_decision() -> None:
    with pytest.raises(TicketNotEditableError):
        status_after_decision(_ticket(Status.CLOSED), ResolutionDecision.REJECTED)

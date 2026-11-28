import enum
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Enum, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class ResolutionDecision(str, enum.Enum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class TicketResolution(Base):
    """One row per accept/reject decision on a resolved ticket. A ticket
    can be rejected several times before it is finally accepted, so this
    is a history, not a single column on tickets."""

    __tablename__ = "ticket_resolutions"
    __table_args__ = (
        # A rejection must say why, so the agent knows what to fix. Enforced
        # here as well as in the schema, so no code path can skip it.
        CheckConstraint(
            "decision <> 'rejected' OR (note IS NOT NULL AND length(trim(note)) > 0)",
            name="ck_ticket_resolutions_rejection_note",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id"), index=True)
    decision: Mapped[ResolutionDecision] = mapped_column(
        Enum(ResolutionDecision, name="resolution_decision", values_callable=lambda e: [m.value for m in e])
    )
    note: Mapped[str | None] = mapped_column(String(2000))
    decided_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

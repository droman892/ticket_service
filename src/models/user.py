import enum
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class Role(str, enum.Enum):
    AGENT = "agent"
    ADMIN = "admin"


class User(Base):
    __tablename__ = "users"
    # A password change sets token_version to a SQL expression (see
    # apply_password_hash), so the new value exists only in the database.
    # Without this the attribute is expired after the flush, and reading it
    # would need a lazy load that async code cannot make. With it, the flush
    # loads back every expired column that has a server default or an
    # onupdate (updated_at by RETURNING, token_version by a SELECT in the
    # same transaction), so the object holds the stored values.
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    # Stored lowercased (see schemas.user.Email), so the unique index is
    # effectively case-insensitive without needing a functional index.
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    # Copied into every access token as the "ver" claim. Any password
    # change increments it, which makes every token issued before the
    # change fail get_current_user's check — the only way to revoke a
    # stateless JWT short of waiting out its expiry.
    token_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    role: Mapped[Role] = mapped_column(Enum(Role, name="role", values_callable=lambda e: [m.value for m in e]))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

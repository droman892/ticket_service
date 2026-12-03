from sqlalchemy.exc import IntegrityError


def constraint_name(exc: IntegrityError) -> str | None:
    """The name of the constraint a failed write violated, or None if the
    driver didn't report one.

    SQLAlchemy's asyncpg dialect wraps the driver error twice. exc.orig is
    the dialect's own DBAPI-style IntegrityError, which carries only the
    SQLSTATE, and it is raised from asyncpg's exception (for example
    UniqueViolationError), which names the constraint. Reaching into that
    is driver-specific, so anything unexpected gives None, never a crash.
    """
    driver_error = exc.orig.__cause__ if exc.orig is not None else None
    name = getattr(driver_error, "constraint_name", None)
    return name if isinstance(name, str) else None

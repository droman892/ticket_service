from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from .config import database_connect_args, get_settings


def make_engine(database_url: str, **options: Any) -> AsyncEngine:
    # hide_parameters keeps bound values out of database error messages, which
    # reach the logs. Those values include password hashes and reset-token hashes.
    #
    # pool_pre_ping checks each pooled connection with a round trip before
    # handing it out, and replaces it if the server has closed it. Neon
    # closes every connection when it suspends an idle database, and a
    # restart or failover anywhere does the same, so without the check the
    # first request afterwards would fail with a 500. pool_recycle alone
    # would not help, because the server can close a connection at any age.
    return create_async_engine(
        database_url,
        hide_parameters=True,
        pool_pre_ping=True,
        connect_args=database_connect_args(database_url),
        **options,
    )


engine = make_engine(get_settings().database_url)
async_session_factory = async_sessionmaker(engine, expire_on_commit=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one session per request, closed when the request ends."""
    async with async_session_factory() as session:
        yield session

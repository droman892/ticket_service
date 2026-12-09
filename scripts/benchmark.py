"""Measures the two performance requirements in docs/requirements.md §4.

1. GET /tickets (paginated, filtered, sorted) under 200 ms at p95 against
   a 100,000-row table.
2. A 10,000-row CSV import in under 10 seconds.

It runs against its own database (ticket_service_bench by default, created
if missing), never the dev or test database, and empties it before seeding.
Requests go through the real app in-process (httpx ASGITransport), so the
numbers cover routing, validation, auth, the ORM and PostgreSQL, but not
network or uvicorn overhead.

Usage, from the project root with the database container running:

    .venv\\Scripts\\python scripts/benchmark.py
    .venv\\Scripts\\python scripts/benchmark.py --rows 100000 --requests 200
"""

import argparse
import asyncio
import os
import random
import sys
import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CUSTOMERS = [f"Customer {n:03d}" for n in range(200)]
PRIORITIES = ["low", "medium", "high"]
WORKING = ["open", "in_progress", "awaiting_customer", "on_hold", "resolved", "closed"]


def _bench_url(test_url: str) -> str:
    parts = urlsplit(test_url)
    return urlunsplit(parts._replace(path="/ticket_service_bench"))


def _plain(url: str) -> str:
    # asyncpg takes postgresql://, SQLAlchemy needs postgresql+asyncpg://.
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


async def _ensure_database(url: str) -> None:
    parts = urlsplit(_plain(url))
    name = parts.path.lstrip("/")
    admin = await asyncpg.connect(urlunsplit(parts._replace(path="/postgres")))
    try:
        exists = await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name)
        if not exists:
            await admin.execute(f'CREATE DATABASE "{name}"')
            print(f"created database {name}")
    finally:
        await admin.close()


def _migrate(url: str) -> None:
    from alembic.config import Config

    from alembic import command

    config = Config(str(ROOT / "alembic.ini"))
    # Escaped for configparser, where "%" starts an interpolation, as
    # alembic/env.py does.
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    command.upgrade(config, "head")


async def _seed(url: str, rows: int, agents: int) -> list[int]:
    from src.core.security import hash_password

    connection = await asyncpg.connect(_plain(url))
    try:
        await connection.execute(
            "TRUNCATE ticket_resolutions, password_reset_tokens, tickets, users RESTART IDENTITY CASCADE"
        )
        password_hash = hash_password("benchmark-password")
        await connection.copy_records_to_table(
            "users",
            records=[(f"agent{n}", f"agent{n}@example.com", password_hash, "agent") for n in range(agents)]
            + [("admin", "admin@example.com", password_hash, "admin")],
            columns=["username", "email", "password_hash", "role"],
        )
        agent_ids = [r["id"] for r in await connection.fetch("SELECT id FROM users WHERE role = 'agent' ORDER BY id")]

        rng = random.Random(42)  # noqa: S311 (seeded so every run benchmarks the same data)
        records = []
        for n in range(rows):
            status = "new" if n % 10 == 0 else rng.choice(WORKING)
            records.append(
                (
                    f"{100_000_000 + n:09d}",
                    rng.choice(CUSTOMERS),
                    rng.choice(PRIORITIES),
                    status,
                    Decimal(rng.randint(1, 80)) / 2,
                    None if status == "new" else rng.choice(agent_ids),
                )
            )
        started = time.perf_counter()
        await connection.copy_records_to_table(
            "tickets",
            records=records,
            columns=["ticket_id", "customer", "priority", "status", "hours", "assigned_agent_id"],
        )
        await connection.execute("ANALYZE tickets")
        print(f"seeded {rows:,} tickets in {time.perf_counter() - started:.1f}s")
        return agent_ids
    finally:
        await connection.close()


def _listing_queries(agent_ids: list[int]) -> list[str]:
    """A spread of what the UI would ask: defaults, each filter, each sort,
    deep pages and combined filters."""
    rng = random.Random(7)  # noqa: S311 (seeded so every run sends the same queries)
    queries = ["/tickets", "/tickets?page=50", "/tickets?page=1000&page_size=100"]
    for _ in range(30):
        queries += [
            f"/tickets?customer={rng.choice(CUSTOMERS).replace(' ', '%20')}",
            f"/tickets?status={rng.choice(WORKING)}&sort=hours&order=asc",
            f"/tickets?assigned_agent_id={rng.choice(agent_ids)}&sort=updated_at",
            f"/tickets?priority={rng.choice(PRIORITIES)}&status={rng.choice(WORKING)}&page={rng.randint(1, 20)}",
            f"/tickets?sort=customer&order=asc&page={rng.randint(1, 300)}",
            "/tickets/summary",
        ]
    return queries


def _percentile(samples: list[float], pct: float) -> float:
    ordered = sorted(samples)
    index = max(0, min(len(ordered) - 1, round(pct / 100 * len(ordered)) - 1))
    return ordered[index]


async def _run(url: str, requests: int, agent_ids: list[int], import_rows: int) -> int:
    # The app's engine reads DATABASE_URL when src.db is first imported.
    # main() already read and cached the settings, so the cache is cleared
    # before src.main (and with it src.db) is imported. Otherwise the engine
    # is built from the cached dev URL, and every request fails with a 401
    # because the benchmark's users only exist in the bench database.
    os.environ["DATABASE_URL"] = url
    from src.config import get_settings

    get_settings.cache_clear()

    from httpx import ASGITransport, AsyncClient

    from src.core.security import create_access_token
    from src.main import app

    if get_settings().database_url != url:
        raise SystemExit("refusing to run: the app would benchmark a different database than the one seeded")
    token = create_access_token(user_id=agent_ids[0], role="agent", token_version=0, settings=get_settings())
    headers = {"Authorization": f"Bearer {token}"}
    queries = _listing_queries(agent_ids)

    failures = 0
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://bench") as client:
        for query in queries[:10]:  # warm the connection pool and caches
            await client.get(query, headers=headers)

        timings: list[float] = []
        for n in range(requests):
            query = queries[n % len(queries)]
            started = time.perf_counter()
            response = await client.get(query, headers=headers)
            timings.append((time.perf_counter() - started) * 1000)
            if response.status_code != 200:
                print(f"unexpected {response.status_code} for {query}")
                failures += 1

        p50, p95, p99 = (_percentile(timings, p) for p in (50, 95, 99))
        listing_ok = p95 < 200
        print(
            f"GET /tickets x{requests}: p50 {p50:.1f} ms, p95 {p95:.1f} ms, p99 {p99:.1f} ms, "
            f"max {max(timings):.1f} ms  -> {'PASS' if listing_ok else 'FAIL'} (target p95 < 200 ms)"
        )

        admin_id = agent_ids[-1] + 1
        admin_token = create_access_token(user_id=admin_id, role="admin", token_version=0, settings=get_settings())
        lines = ["ticket_id,customer,priority,status,hours"]
        lines += [f"{900_000_000 + n:09d},Import {n % 50},medium,new,1.5" for n in range(import_rows)]
        content = ("\n".join(lines) + "\n").encode("utf-8")
        started = time.perf_counter()
        response = await client.post(
            "/tickets/import",
            files={"file": ("bench.csv", content, "text/csv")},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        elapsed = time.perf_counter() - started
        body = response.json()
        import_ok = response.status_code == 200 and body.get("inserted") == import_rows and elapsed < 10
        print(
            f"POST /tickets/import ({import_rows:,} rows, {len(content) / 1024:.0f} KB): {elapsed:.2f}s, "
            f"inserted {body.get('inserted')}  -> {'PASS' if import_ok else 'FAIL'} (target < 10 s)"
        )

    from src.db import engine

    await engine.dispose()
    return 0 if listing_ok and import_ok and failures == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--requests", type=int, default=300)
    parser.add_argument("--agents", type=int, default=25)
    parser.add_argument("--import-rows", type=int, default=10_000)
    parser.add_argument("--database-url", help="defaults to TEST_DATABASE_URL with the name ticket_service_bench")
    args = parser.parse_args()

    from src.config import get_settings

    url = args.database_url or _bench_url(get_settings().test_database_url)
    if urlsplit(url).path.lstrip("/") in {
        urlsplit(get_settings().database_url).path.lstrip("/"),
        urlsplit(get_settings().test_database_url).path.lstrip("/"),
    }:
        print("refusing to run: the benchmark empties its database, so it must not be the dev or test one")
        return 2

    asyncio.run(_ensure_database(url))
    _migrate(url)
    agent_ids = asyncio.run(_seed(url, args.rows, args.agents))
    return asyncio.run(_run(url, args.requests, agent_ids, args.import_rows))


if __name__ == "__main__":
    raise SystemExit(main())

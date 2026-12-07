# ticket_service

An authenticated backend API for managing support tickets: agents and admins log in, view and update tickets, bulk-import them from CSV, and pull status/priority/customer summaries. Built as the backend counterpart to [csv_extractor](../csv_extractor) — same ticket fields and validation rules, now served over HTTP with real users, roles, and a database instead of local file processing.

**Status: early development.** Every endpoint in `docs/requirements.md` is implemented and tested. Still ahead: observability/hardening, a documented security review, and the full README/ADR pass.

## Problem

`csv_extractor` processes ticket CSVs locally, one file at a time, with no persistence, no users, and no way for multiple people to work the same ticket queue. `ticket_service` is the version of that problem that a small support team could actually run day to day: shared ticket state in a real database, per-agent ownership rules, and an API that could sit behind a real frontend later.

## Who it's for

A small support team with two kinds of users:
- **Agents**, who work an assigned queue of tickets.
- **Admins**, who manage user accounts, can edit or reassign any ticket, and run bulk CSV imports.

Full detail on what each role can and can't do is in `docs/requirements.md`.

## Features

See `docs/requirements.md` for the full, locked specification. At a high level: authenticated login, self-service password changes and emailed reset codes, ticket CRUD with an enforced seven-status lifecycle (`new` through `resolved` to `closed`, with the customer's accept/reject decision recorded and a closed ticket permanently immutable), per-agent ownership rules, filtered/paginated/sorted ticket listing, status/priority/customer summaries, and admin-only CSV bulk import with a per-row validation report.

**Implemented so far:**

- `POST /auth/login` (bearer token, 60-minute TTL), password hashing, and the `get_current_user`/`require_role` dependencies every other endpoint builds on.
- `POST /auth/change-password` (any logged-in user, current password required) and `POST /auth/password-reset/request` and `/confirm` (an emailed single-use code). Any password change logs that user out everywhere.
- Admin-only `GET /users`, `POST /users` and `PATCH /users/{id}`. There is no delete endpoint because accounts are deactivated, never removed.
- `POST /tickets`, `GET /tickets/{id}` and `PATCH /tickets/{id}` with ownership rules and the lifecycle rules. An agent edits only their own assigned tickets and can never reassign one. Every ticket starts `new`, moves only along the allowed transitions, and leaves `resolved` only through `POST /tickets/{id}/resolution`, where a rejection requires a note.
- `GET /tickets` (filter/sort on every column but `id`, default page size 30, max 100) and `GET /tickets/summary` (counts by status/priority/customer).
- Admin-only `POST /tickets/import` (CSV, 5 MB cap). It reuses the same validation as `POST /tickets` row by row and reports every skipped row with a reason rather than failing the whole file. Its `create` mode never touches existing tickets, and its `update` mode advances them where the lifecycle allows.
- An unauthenticated `GET /health` that reports whether the API can reach its database, for container healthchecks and uptime monitors.

## Architecture

FastAPI + PostgreSQL (SQLAlchemy 2.0, async, `asyncpg`), layered as routers (HTTP concerns only) → services (business logic, permission and lifecycle rules) → repositories (database access). Config and secrets come from environment variables, never from code (see `.env.example`).

```
src/
  main.py          FastAPI app
  config.py        environment-based settings
  db.py            async engine/session setup
  api/             routers (HTTP layer)
  services/        business logic, permission/lifecycle rules
  repositories/     database access
  models/          SQLAlchemy ORM models (source of truth for the schema)
  schemas/         Pydantic request/response shapes
  core/            security (password hashing, JWT) and outgoing email
alembic/           database migrations, generated from src/models
tests/             mirrors src/ and runs against a real Postgres test database
docs/
  requirements.md  full functional/non-functional spec, acceptance criteria
  adr/             architecture decision records
docker-compose.yml local Postgres for dev + a separate test database, and Mailpit for local email
```

Two Postgres databases run side by side in the same container: `ticket_service` for local dev, `ticket_service_test` for the test suite, so tests never touch dev data (see `scripts/init-test-db.sql`).

Schema changes go through Alembic migrations rather than SQLAlchemy's `create_all()`. `create_all()` only creates missing tables and never alters an existing one, so adding a column or changing a constraint later would mean dropping the table and losing its data. Each migration is a versioned, reviewable step that upgrades a database in place, and the `alembic_version` table records which step each database has reached. The same migrations build both the dev and test databases, so tests run against the exact schema the app uses.

## Setup

Requires Python 3.13 and Docker Desktop (for local PostgreSQL and a local mail catcher). Run every command from the project root, because the app reads `.env` from the current directory.

**1. Install and configure (once).**

```powershell
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
copy .env.example .env   # then fill in real values — never commit .env
git config core.hooksPath .githooks
```

The last line turns on the Git hooks in `.githooks/`, which run the quality gates described under [Tests](#tests) before each commit and push.

**2. Start the Docker engine.** Open Docker Desktop and wait until it reports "Engine running". `docker version` should then print both a Client and a Server section. An error under Server means the engine has not finished starting.

**3. Start the database and mail catcher.**

```powershell
docker compose up -d
docker compose ps
```

Wait until both services show `(healthy)`. Data lives in the `pgdata` volume, so it survives container restarts. The `mailpit` service catches every email the app sends (password reset codes) and shows it at `http://127.0.0.1:8025`. Nothing is delivered to a real inbox, and the default SMTP settings in `.env.example` already point at it.

**4. Apply migrations.** This creates the tables on a fresh database and does nothing if the database is already current.

```powershell
.venv\Scripts\python -m alembic upgrade head
```

Users that existed before email addresses were added receive a placeholder such as `user8@example.invalid`. Set a real address with `PATCH /users/{id}` before that user tries a password reset.

**5. Create the first admin (once per fresh database).** Every user-management endpoint requires an admin, so the first admin is created by calling the service layer directly. This runs the same validation and password hashing as `POST /users` and skips only the HTTP-layer admin check. It asks for an email address and then a password, and the password prompt does not echo what you type. Paste the whole block, keeping the closing `'@` at the start of its line.

```powershell
.venv\Scripts\python -c @'
import asyncio, getpass
from src.db import async_session_factory
from src.models import Role
from src.schemas.user import UserCreate
from src.services.user_service import create_user

async def main():
    email = input('Admin email: ')
    data = UserCreate(username='admin', email=email, password=getpass.getpass('New admin password (8+ chars): '), role=Role.ADMIN)
    async with async_session_factory() as session:
        user = await create_user(session, data)
        print('Created user', user.id, user.username, user.role.value)

asyncio.run(main())
'@
```

Every later account is created through `POST /users`.

## Usage

Start the API server (the database container must be running):

```powershell
.venv\Scripts\python -m uvicorn src.main:app --reload
```

`src.main:app` tells Uvicorn to import the module `src/main.py` and serve the FastAPI object named `app`. By default it listens on `http://127.0.0.1:8000`, which is reachable only from this machine. `--reload` restarts the server when code changes and is meant for development only. Other common options are `--host` and `--port`, and `.venv\Scripts\python -m uvicorn --help` lists the rest.

The server keeps running until you stop it, so use a second terminal for other commands.

### Checking health

`GET /health` needs no token, so a container healthcheck or uptime monitor can call it directly.

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
```

It returns `200` with `{"status": "ok"}` when the database answers `SELECT 1` within 2 seconds. Otherwise it returns `503` with `{"status": "unavailable", "detail": "Database check failed"}`. The body is a fixed message, so it never names the database host or the driver's error, and the log records only the exception type. Monitors should treat any status other than `200` as down. A pool that is fully busy under load can also produce a `503`, so a restart policy based on this check should allow a few consecutive failures before acting.

### Calling the API from the browser

With the server running, open `http://127.0.0.1:8000/docs` for interactive API documentation generated from the code (Swagger UI, built from the OpenAPI description at `/openapi.json`). The root URL `/` has no route and returns `404`.

1. Open `POST /auth/login`, choose "Try it out", and send your username and password.
2. Copy the `access_token` value from the response.
3. Choose "Authorize" at the top of the page and paste the token. Every request from the page now carries it.

Tokens expire after 60 minutes, after which requests return `401` until you log in again.

### Calling the API from PowerShell

Authorization is a single `Authorization: Bearer <token>` header sent with every request. The server keeps no login session.

```powershell
$login = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/auth/login `
  -ContentType "application/json" `
  -Body '{"username": "<username>", "password": "<password>"}'
$headers = @{ Authorization = "Bearer $($login.access_token)" }

Invoke-RestMethod -Uri http://127.0.0.1:8000/users -Headers $headers
Invoke-RestMethod -Uri http://127.0.0.1:8000/tickets -Headers $headers
```

### Changing or resetting a password

Any logged-in user can change their own password with `POST /auth/change-password`, sending `current_password` and `new_password`. A user who has forgotten theirs follows these steps.

1. Send `POST /auth/password-reset/request` with `{"email": "<address>"}`. The response is always `202` with the same message, whether or not the address belongs to an account.
2. Open the Mailpit inbox at `http://127.0.0.1:8025` and copy the reset code from the email. It works once and expires after 30 minutes.
3. Send `POST /auth/password-reset/confirm` with `{"code": "<code>", "new_password": "<new password>"}`.

Every password change, including one an admin makes through `PATCH /users/{id}`, invalidates the user's existing tokens. Log in again afterward.

### Inspecting the database

`psql` runs inside the database container, so nothing extra needs installing.

```powershell
docker compose exec db psql -U ticket_service -d ticket_service -c "select id, username, email, role, is_active from users order by id;"
```

Docker Desktop offers the same through the container's Exec tab, where `psql -U ticket_service -d ticket_service` opens an interactive session (`\dt` lists tables, `\q` quits). User IDs can have gaps because Postgres never reuses a sequence value, even after a rolled-back insert.

### Stopping

Press `Ctrl+C` in the server's terminal, then run `docker compose stop` to stop the database and Mailpit and keep the data. `docker compose down -v` also deletes the `pgdata` volume, which erases every user and ticket, so setup steps 4 and 5 must be repeated afterward.

## Tests

Requires the Postgres container to be running (`docker compose up -d db`) — the test suite runs real migrations against `ticket_service_test` and exercises actual database constraints, not mocks. Mailpit is not needed because tests replace the email sender with an in-memory outbox and never open an SMTP connection.

```powershell
.venv\Scripts\python -m pytest
.venv\Scripts\python -m mypy
```

The test database is shared, so a session takes a PostgreSQL advisory lock before migrating it. A second `pytest` run started at the same time prints "waiting for another test run to release the test database" and waits up to 300 seconds, then fails with a message naming the lock.

The commit that reformatted the code with `ruff format` is listed in `.git-blame-ignore-revs`. GitHub applies it automatically, and a local `git blame` applies it after `git config blame.ignoreRevsFile .git-blame-ignore-revs`.

### Quality gates

Every gate lives once in `scripts/repo_checks.py`. The Git hooks and GitHub Actions (`.github/workflows/ci.yml`) both call it, so a commit meets the same rules on a laptop as on GitHub. Run any gate by hand with `.venv\Scripts\python scripts/repo_checks.py <gate>`.

| Gate | What fails it | pre-commit | pre-push | CI |
|---|---|---|---|---|
| `terms` | Blocked third-party tool names or co-author trailers in files, paths, commit messages, author identities, branch names, pull requests or repository metadata | staged files and message | pushed commits and refs | full tree and history |
| `secrets` | Keys, tokens, credentials in URLs, high-entropy values in secret-named variables, and files such as `.env` or `*.pem` | staged files | pushed tree | tree, plus gitleaks over all history |
| `lint` | Ruff findings, including leftover `print()` and `breakpoint()` calls, or code that `ruff format` would change (migrations in `alembic/versions/` are excluded) | yes | yes | yes |
| `typecheck` | mypy errors | | yes | yes |
| `build` | Inconsistent dependencies, a module that does not compile, an app that does not import, or more than one migration head | | yes | yes |
| `docs` | A setting missing from `.env.example`, an API route missing from the docs, or a file path, link or ADR in the docs that does not exist | | yes | yes |
| `audit` | A dependency with a known vulnerability (pip-audit) | | yes | yes, and every Monday |
| `tests` | Any failing test, or total coverage below the floor (`fail_under` in `pyproject.toml`) | | yes | yes |

The pre-push hook runs every gate even after one fails, so a single run lists everything to fix. It ends with a desktop notification that says whether the push went ahead. A full run takes about a minute, mostly the test suite. CI runs the tests against a throwaway PostgreSQL service container with a JWT secret generated for that run. The audit also runs every Monday, because new advisories are published against versions that have not changed. `--no-verify` skips a hook, but CI runs the same gates, so it only moves the failure to GitHub.

The blocked terms are stored as SHA-256 digests, so the list does not appear in the repository itself. `scripts/repo_checks.py hash-term <word>` prints the digest to add a new one.

## Security notes

Full detail will live in `docs/security.md` once there's an API surface to review. Headline expectations are captured in `docs/requirements.md` §4 (password hashing, parameterized queries only, server-side role checks, no secrets in code/logs/README).

Password reset follows ADR 0002. The reset request endpoint answers identically whether or not an account exists and sends its email in the background, so neither the response nor its timing reveals which addresses are registered. Reset codes are random, single-use, expire after 30 minutes, and are stored only as SHA-256 hashes. An admin email change, admin password change or deactivation cancels every unused code, so a code left in an old or compromised inbox cannot undo it. Each access token carries the user's `token_version`, which every password change increments, so a change revokes all earlier tokens instead of leaving them valid until expiry. Mailpit's ports are bound to `127.0.0.1` because its inbox holds live reset codes.

Every request body is capped by `src/api/body_limit.py`, so an unauthenticated client cannot make `POST /auth/login` or any other route read and parse an arbitrarily large body. The default limit is 1 MB. The CSV import declares its own larger allowance on the route itself (the 5 MB file plus room for the multipart framing). The limit is checked when a route reads its body. A request whose Content-Length is over the route's limit gets `413` before any of the body is read and before authentication, and a chunked body is cut off with `413` on the first chunk that passes the limit. A route that never reads its body, such as `GET /health`, a 404 or a 405, answers normally. Any response that goes out while part of the request body is still unread, including every `413`, carries `connection: close`, so the server closes the connection instead of reading and discarding the rest of the body. A request with no body, or one whose body was read to the end, keeps its connection open. The server therefore never reads more than the route's limit, plus the chunk that crossed it and the small amount Uvicorn buffers from the socket ahead of the application. The size check runs before authentication, so an anonymous caller also gets the import route's 5 MB allowance on `POST /tickets/import`, and a rate limit at the reverse proxy is the mitigation. Closing a socket that still has unread data can make a client report a connection reset instead of the `413`, so in production the reverse proxy should close connections with lingering close (the nginx default), which delivers the response first. A size check inside the route alone would run only after FastAPI had already received and parsed the whole body. Every request body and URL is also checked for NUL characters in one place, which PostgreSQL text cannot store, so a new field, a query parameter or a nested model cannot bypass the check.

Dependencies are checked against the PyPI and OSV advisory databases with `pip-audit`, both in CI on a fresh install and in the pre-push hook on the local `.venv`. Any finding fails the check. An advisory can be accepted only by adding it to `ACCEPTED_ADVISORIES` in `scripts/repo_checks.py` with the reason and a date to revisit, so every exception is visible in review. Secrets are blocked before a commit is created, again before a push, and in CI, where gitleaks also scans the whole history. CI actions are pinned to commit SHAs, and the workflow token is read-only.

## Limitations

`GET /health` is unauthenticated and each call briefly takes a connection from the database pool, so in production it should be rate-limited or reachable only from the internal network, enforced at the reverse proxy.

No frontend and no cloud deployment. The first admin is created with a one-off command rather than a dedicated CLI. `GET /users` returns every account without pagination, which suits a support team's size but would need paging for a much larger user base. Login and reset requests are not rate limited, so repeated reset requests can flood a user's inbox, although each new code cancels the previous one. Reset emails carry a code to submit through the API rather than a link, because there is no frontend for a link to open. See `docs/requirements.md` §6 for the full list of non-goals.

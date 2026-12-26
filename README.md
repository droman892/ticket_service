# ticket_service

An authenticated backend API for managing support tickets. Agents and admins log in, view and update tickets, bulk-import them from CSV, and pull status, priority and customer summaries. It is the backend counterpart to [csv_extractor](../csv_extractor), with the same ticket fields and validation rules, now served over HTTP with real users, roles and a database instead of local file processing.

**Status: complete for v1.** Every requirement in `docs/requirements.md` is implemented and tested, including the measured performance targets and the rate limits added after v1. The "Planned next" section of `docs/requirements.md` lists the agreed directions for a later version.

## Problem

`csv_extractor` processes ticket CSVs locally, one file at a time, with no persistence, no users and no way for several people to work the same ticket queue. `ticket_service` is the version of that problem a small support team could run day to day. It has shared ticket state in a real database, per-agent ownership rules, and an API that a frontend could sit on later.

## Who it's for

A small support team with two kinds of users:
- **Agents**, who work an assigned queue of tickets.
- **Admins**, who manage user accounts, can edit or reassign any ticket, and run bulk CSV imports.

Full detail on what each role can and can't do is in `docs/requirements.md`.

## Business case

No real team has used this service yet, so this section makes no claim about time or money saved. Its only figures are the benchmark results measured under [Performance](#performance).

**Who it is meant for.** A small support team that works tickets out of a shared spreadsheet, an email inbox or CSV files passed between people. Someone on the team has to put the status report together by hand.

**What goes wrong without it**

- Tickets get lost or worked twice, because nothing records who owns each one.
- Anyone can edit any row, so a ticket can be closed by mistake or reopened without anyone noticing, and nothing shows who did it.
- Counts by status, priority and customer are compiled by hand, again for every report.
- Merging CSVs from several people brings in duplicate ticket IDs, misspelled statuses and shifted columns, which then flow into reports.

**What changes with ticket_service**

- Every ticket has at most one owner, and only that agent or an admin can edit it.
- Status moves only along the lifecycle, and a closed ticket can never change again.
- Counts by status, priority and customer come from one call to `GET /tickets/summary`.
- Existing CSVs import in bulk, and every rejected row is reported with its row number and a reason. Measured, a 10,000-row import took 1.95 s and listing 100,000 tickets had a p95 of 141 ms, from one run on a development laptop.

**Compared with the alternatives**

| | Spreadsheet or shared CSV | Hosted help desk (Zendesk or Freshdesk style) | ticket_service |
|---|---|---|---|
| Ongoing cost | Already paid for | A fee per agent seat | Hosting and upkeep, with no per-seat fee |
| Where the data lives | A shared drive | The vendor's cloud | The team's own server |
| Ownership and lifecycle rules | By convention only | Enforced | Enforced, including under concurrent edits |
| Bringing in existing CSVs | Copy and paste | The vendor's importer | Bulk import with a per-row report |
| Email intake, customer portal, SLAs, a UI | No | Yes | No, the service is an API only |

A hosted help desk is the better choice for a team that wants email intake, a customer portal, SLA timers and a finished interface without running a server. It also keeps a full change history, which this service does not (only resolution decisions and a per-request log are kept). ticket_service fits a team that must keep ticket data on its own infrastructure, wants to avoid per-seat pricing as it grows, or wants strict rules behind its own tools through the API.

**Why plain rules instead of a model?** The rules here have exact answers, specifically who may edit a ticket, which status may follow which, and whether a value is valid. Deterministic code gives the same answer every time, costs nothing per request and is covered by tests, while a model would add cost and the chance of a wrong answer. A model could later help with triage on top of these rules, for example by suggesting a priority or an owner for a new ticket, while the API still decides what may be applied.

**When it is wrong.** A request that breaks a rule is refused with a clear error and changes nothing. Lifecycle rules and row locks stop an invalid status change or a race between two edits from corrupting a ticket, and an import reports every skipped row, so an admin can fix the file and run it again. A wrong but valid value, such as the wrong priority, still needs a person to notice and correct it.

## Features

`docs/requirements.md` is the full, locked specification.

**Authentication**

- `POST /auth/login` returns a bearer token that expires after 60 minutes.
- Any logged-in user can change their password with `POST /auth/change-password`.
- A user who has forgotten their password resets it with an emailed single-use code, through `POST /auth/password-reset/request` and `POST /auth/password-reset/confirm`.
- Any password change logs that user out everywhere.
- Requests are rate-limited, and an over-limit request gets `429` with a `Retry-After` header. Login is limited per client IP, in total and per submitted username. A reset request is limited per client IP and per submitted email, a reset confirm per client IP only, a password change per user, and the CSV import per admin.

**User management (admin only)**

- `GET /users`, `POST /users` and `PATCH /users/{id}`.
- There is no delete endpoint. Accounts are deactivated, never removed.
- The last active admin cannot be deactivated or demoted.

**Agent names (any logged-in user)**

- `GET /agents` returns the id, username and active state of every agent, so a client can show who a ticket belongs to. Email addresses stay admin-only.

**Tickets**

- `POST /tickets`, `GET /tickets/{id}` and `PATCH /tickets/{id}`, with ownership and lifecycle rules.
- An agent edits only their own assigned tickets and can never reassign one.
- Every ticket starts `new` and moves only along the allowed transitions.
- A ticket leaves `resolved` only through `POST /tickets/{id}/resolution`, which records the customer's decision and needs a note for a rejection.
- A closed ticket is immutable for everyone.

**Listing and summaries**

- `GET /tickets` filters and sorts on every column but `id`, with a default page size of 30 and a maximum of 100.
- `GET /tickets/summary` counts tickets by status, priority and customer.

**CSV import (admin only)**

- `POST /tickets/import` accepts a CSV of up to 5 MB, including one saved by Excel.
- Each row is validated with the same rules as `POST /tickets`. Every skipped row is reported with a reason instead of failing the whole file.
- `create` mode never touches existing tickets, and `update` mode advances them where the lifecycle allows.

**Operations**

- An unauthenticated `GET /health` for container healthchecks and uptime monitors.
- One structured JSON log line per request.
- Browser access for the websites listed in `CORS_ALLOWED_ORIGINS`, and none by default.
- A command that creates the first admin.
- A Docker image.

## Architecture

FastAPI and PostgreSQL (SQLAlchemy 2.0, async, `asyncpg`), layered as routers (HTTP concerns only), then services (business rules, permissions and the lifecycle), then repositories (database access). Configuration and secrets come from environment variables, never from code (see `.env.example`).

```
src/
  main.py          FastAPI app, middleware and error handlers
  cli.py           first-admin command
  config.py        environment-based settings
  db.py            async engine and session setup
  api/             routers, request-size limit, rate limits, request log, health check
  services/        business logic, permission and lifecycle rules
  repositories/    database access
  models/          SQLAlchemy ORM models (source of truth for the schema)
  schemas/         Pydantic request and response shapes
  core/            password hashing, JWT, email, JSON logging and the rate limiter
alembic/           database migrations, generated from src/models
tests/             mirrors src/ and runs against a real Postgres test database
scripts/           quality gates and the performance benchmark
docs/
  requirements.md  functional and non-functional spec, acceptance criteria
  security.md      threat model, controls and accepted risks
  adr/             architecture decision records
Dockerfile         the API as a container image
docker-compose.yml local Postgres (dev and test databases) and Mailpit for email
```

Two Postgres databases run side by side in the same container. `ticket_service` is for local development and `ticket_service_test` is for the test suite, so tests never touch dev data (see `scripts/init-test-db.sql`).

Schema changes go through Alembic migrations rather than SQLAlchemy's `create_all()`. `create_all()` only creates missing tables and never alters an existing one, so adding a column or changing a constraint later would mean dropping the table and losing its data.

Each migration is a versioned, reviewable step that upgrades a database in place. The same migrations build both the dev and test databases, so tests run against the exact schema the app uses.

Rules that span requests are enforced in the database.

- Uniqueness comes from constraints.
- Every ticket write locks its row before checking ownership and the lifecycle.
- Admin removals are serialized, so two admins can't demote each other at once (ADR 0004).

The decisions behind the framework, password reset, ticket lifecycle, locking, hosting and rate limits are in `docs/adr/`.

## Setup

Requires Python 3.13 and Docker Desktop (for local PostgreSQL and a local mail catcher). Run every command from the project root, because the app reads `.env` from the current directory.

**1. Install and configure (once).**

```powershell
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
copy .env.example .env   # then fill in real values, and never commit .env
git config core.hooksPath .githooks
```

Generate the `JWT_SECRET` value with `.venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(48))"`. The app refuses to start with the placeholder or with anything shorter than 32 characters. The last line turns on the Git hooks in `.githooks/`, which run the quality gates described under [Tests](#tests) before each commit and push.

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

**5. Create the first admin (once per fresh database).** Every user-management endpoint requires an admin, so the first one is created from the command line. It runs the same validation and password hashing as `POST /users` and skips only the HTTP-layer admin check.

```powershell
.venv\Scripts\python -m src.cli create-admin --username admin --email you@example.com
```

It asks for the password twice without echoing it. For an unattended setup it reads the password from the `ADMIN_PASSWORD` environment variable instead. It never accepts the password as an argument, because arguments are visible in the process list and saved in shell history. Every later account is created through `POST /users`.

## Usage

Start the API server (the database container must be running):

```powershell
.venv\Scripts\python -m uvicorn src.main:app --reload
```

`src.main:app` tells Uvicorn to import `src/main.py` and serve the FastAPI object named `app`. By default it listens on `http://127.0.0.1:8000`, which is reachable only from this machine. `--reload` restarts the server when code changes and is for development only. The server keeps running until you stop it, so use a second terminal for other commands.

### Calling the API from the browser

With the server running, open `http://127.0.0.1:8000/docs` for interactive API documentation generated from the code (Swagger UI, built from `/openapi.json`). The root URL `/` has no route and returns `404`.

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

### Checking health

`GET /health` needs no token, so a container healthcheck or uptime monitor can call it directly.

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
```

It returns `200` with `{"status": "ok"}` when the database answers `SELECT 1` within 2 seconds. Otherwise it returns `503` with `{"status": "unavailable", "detail": "Database check failed"}`. Monitors should treat any status other than `200` as down.

A pool that is fully busy under load can also produce a `503`, so a restart policy based on this check should allow a few consecutive failures before acting.

### Logs

When the server runs, every log line is a JSON object on stdout, ready for a log collector. Each request produces one line like this one.

```json
{"timestamp": "2026-12-07T18:22:55.909+00:00", "level": "INFO", "logger": "src.api.request_log", "message": "request", "request_id": "0807701cd5ce4c64b0fb5ccb803e06dd", "method": "GET", "path": "/tickets", "status": 200, "duration_ms": 42.8, "user_id": 3, "role": "agent"}
```

Every response carries the same id in its `X-Request-ID` header, including a `500`, so a reported id finds the request and any traceback logged with it. A CSV import adds a line with its row counts. Query strings, headers and bodies are never logged. `LOG_LEVEL` sets the level (`INFO` by default).

### Inspecting the database

`psql` runs inside the database container, so nothing extra needs installing.

```powershell
docker compose exec db psql -U ticket_service -d ticket_service -c "select id, username, email, role, is_active from users order by id;"
```

Docker Desktop offers the same through the container's Exec tab, where `psql -U ticket_service -d ticket_service` opens an interactive session (`\dt` lists tables, `\q` quits).

### Stopping

Press `Ctrl+C` in the server's terminal, then run `docker compose stop` to stop the database and Mailpit and keep the data. `docker compose down -v` also deletes the `pgdata` volume, which erases every user and ticket, so setup steps 4 and 5 must be repeated afterward.

## Running in Docker

The `Dockerfile` builds the API as an image that runs as an unprivileged user, holds no configuration or secrets, and checks its own health through `GET /health`. All configuration comes from environment variables at run time, and `TEST_DATABASE_URL` is not needed.

```powershell
docker build -t ticket-service .
```

To try it against the Compose database, put `DATABASE_URL` (with the host `db` instead of `127.0.0.1`), `JWT_SECRET` and any SMTP settings in a file such as `.env.docker`, which `.gitignore` and `.dockerignore` both exclude. Then run the migrations, create the first admin, and start the API on the Compose network.

```powershell
docker run --rm --network ticket_service_default --env-file .env.docker ticket-service python -m alembic upgrade head
docker run --rm -it --network ticket_service_default --env-file .env.docker ticket-service python -m src.cli create-admin --username admin --email you@example.com
docker run -d --name ticket-service --network ticket_service_default --env-file .env.docker -p 127.0.0.1:8000:8000 ticket-service
```

The container serves plain HTTP on port 8000. In a real deployment it sits behind a reverse proxy that terminates TLS, and `FORWARDED_ALLOW_IPS` names that proxy so the per-IP rate limits see the real client, as `docs/security.md` describes.

## Deploying to Render

Two Render Blueprints deploy the same image with no code change. ADR 0005 (`docs/adr/0005-host-on-render.md`) explains the choice.

| Blueprint | Web service | Database | Migrations | First admin | Cost |
| --- | --- | --- | --- | --- | --- |
| `render.yaml` (deployed) | Free | Neon free, reachable from the internet behind a password and TLS | At every container start | From your machine | $0 |
| `render.production.yaml` (ready) | Starter, always on, one instance | Render Basic-256mb, private network only | Before each deploy | Render Shell | About $13.30 a month |

Both build the `Dockerfile`, serve the API over HTTPS, generate `JWT_SECRET` and deploy a push only after its CI checks pass. Prices and free limits were checked on 2026-12-08 and change often.

Password reset emails need an SMTP provider in both setups. Free Render services cannot connect out on ports 25, 465 or 587, so the free Blueprint uses port 2525. Brevo's free plan offers an SMTP relay on that port and allows 300 emails a day.

### Free deployment (render.yaml)

1. Create a Neon project at neon.com, in a region near Render's Oregon region. In its **Connect** dialog, turn connection pooling off and copy the direct connection string (its host has no `-pooler`). Keep `?sslmode=require&channel_binding=require` on it, because the app turns that into a verified TLS connection.
2. Create a Brevo account, add a verified sender address and create an SMTP key under **SMTP and API**.
3. Sign up at render.com and connect GitHub. Choose **New > Blueprint**, pick this repository and leave the Blueprint Path as `render.yaml`.
4. Enter the `sync: false` values. These are `DATABASE_URL` (the Neon string), `SMTP_HOST` (the host Brevo shows, `smtp-relay.brevo.com` at the time of writing), `SMTP_FROM`, `SMTP_USERNAME` and `SMTP_PASSWORD` (the SMTP key). Then choose **Deploy Blueprint**.
5. Render builds the image and starts the container, which runs `python -m alembic upgrade head` and then serves. Traffic switches over once `GET /health` returns `200`.
6. Create the first admin from your machine, because the free plan has no shell. Copy the Neon string again, then run the commands below in the project folder.

Reading the URL from the clipboard keeps the database password out of the PowerShell history, and the password prompt keeps the admin password out of it. The local `JWT_SECRET` only satisfies the settings check, because the command signs no tokens.

```powershell
$env:DATABASE_URL = Get-Clipboard
$env:JWT_SECRET = .venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(48))"
.venv\Scripts\python -m src.cli create-admin --username admin --email you@example.com
Remove-Item Env:DATABASE_URL, Env:JWT_SECRET
```

The variables override any `.env` file and last only for this PowerShell session. `.venv\Scripts\python -m alembic upgrade head` runs the migrations against Neon the same way, if you ever need it.

7. Open `https://<your-service>.onrender.com/health`, which should return `{"status":"ok"}`. After 15 idle minutes the first request takes about a minute.

<!-- Live URL: add it here after the first deploy, for example "The API runs at https://...onrender.com". -->

### Production deployment (render.production.yaml)

1. Choose **New > Blueprint**, pick this repository and set the Blueprint Path to `render.production.yaml`. It creates its own service and database, named `ticket-service-production`.
2. Enter the SMTP values. Paid services can use port 587.
3. Choose **Deploy Blueprint**. A pre-deploy command runs the migrations before each new version starts, and the container itself only serves.
4. Open the service's **Shell** page and run `python -m src.cli create-admin --username admin --email you@example.com`, which prompts for the password.
5. To move from the free setup, copy the data from Neon with `pg_dump` and `pg_restore`, check the new service, then delete the free one. The production database accepts no outside connections, so allow your own address in the database's access control settings for the copy and remove it afterwards.

In both setups, change a `sync: false` value later on the service's **Environment** page, because Render asks for those values only when a Blueprint is first created.

Render terminates TLS but has no per-route rate limiting, so the application's own limits are the only ones. Render's proxy addresses are not published, so both Blueprints set `FORWARDED_ALLOW_IPS="*"`, and the per-IP limits may then be forgeable.

The per-username and per-email limits do not depend on the address. ADR 0006 (`docs/adr/0006-rate-limits-and-client-address.md`) explains this and gives a check to run after the first deploy.

## Free hosting: accepted trade-offs and paid upgrades

### Trade-offs of the free setup

| Trade-off | Impact | Mitigation | Removed by `render.production.yaml` |
| --- | --- | --- | --- |
| The web service sleeps after 15 idle minutes | The first request after that takes about a minute | None on the free plan | Yes |
| Neon suspends its compute after 5 idle minutes | The first query afterwards waits a few hundred milliseconds, and pooled connections are dropped | The engine checks each connection before use and reconnects | Yes, the database is on Render |
| Migrations run at every container start | Each wake runs a no-op upgrade first, and two overlapping starts could race | One instance, and each upgrade runs in a transaction | Yes, it uses a pre-deploy command |
| No shell | The first admin is created from your machine with the Neon URL | The clipboard and password prompt keep secrets out of shell history | Yes, it has the Render Shell |
| Rate-limit counts are in memory | They reset each time the service sleeps or restarts, so a patient attacker gets fresh limits | Per-account limits still cap each window | Partly. It never sleeps, but counts still reset on deploys and restarts |
| The database is reachable from the internet | Anyone with the password can connect | TLS is required and verified, and the password is long and random | Yes, its database accepts no outside connections |
| Neon free restore window is 6 hours (1 GB of changes) | Data lost longer ago cannot be restored | Export with `pg_dump` now and then | Partly. See the backup upgrade below |
| Render keeps logs for 7 days on the Hobby workspace | Older incidents cannot be investigated | Copy logs you need to keep | No |
| Brevo's free plan sends 300 emails a day | Reset emails stop for the rest of the day past that | The reset limits keep one client from using it up quickly | No |
| Free limits per month (750 Render instance hours, 100 Neon CU-hours) | Past either one, the service or the database is suspended until the next month | One service and short active periods stay well inside them | Yes |

### Paid upgrades

`render.production.yaml` already includes the first two rows. The rest go beyond it.

| Upgrade | What it fixes | Price (checked 2026-12-08) |
| --- | --- | --- |
| Render Starter web service | No sleep, a pre-deploy command and a shell | $7 a month |
| Render Postgres Basic-256mb with 1 GB | A private database with no expiry | $6 a month plus $0.30 per GB |
| Neon Launch, if staying on Neon | A restore window of up to 7 days and scale to zero that can be turned off. IP Allow needs the Scale plan | $0.106 per CU-hour and $0.35 per GB-month, about $15 a month for a small database by Neon's estimate |
| A shared rate-limit store (Render Key Value) | Counts that survive restarts and are shared between instances. Needed before running more than one instance, and not implemented yet | From $10 a month for 256 MB with persistence |
| Edge or WAF rate limiting per route | Limits enforced before requests reach the app, with a trustworthy client address | Unknown, not priced from an official page |
| Render Pro workspace | Logs kept for 14 days instead of 7 | $25 a month plus compute |
| Monitoring and error tracking | Alerts when errors or latency rise | Unknown, not priced from an official page |
| Longer database backups | Point-in-time recovery on Render needs a Pro Postgres plan or higher | Unknown, not priced from an official page |

## Tests

Requires the Postgres container to be running (`docker compose up -d db`). The suite runs real migrations against `ticket_service_test` and exercises actual database constraints and locks, not mocks. Mailpit is not needed because tests replace the email sender with an in-memory outbox.

```powershell
.venv\Scripts\python -m pytest
.venv\Scripts\python -m mypy
```

Besides each endpoint's rules and error shapes, the tests cover the bugs typical of this kind of service, each written as a failing test before it was fixed.

- Inputs that pass validation but crash the database driver.
- Excel's CSV quirks.
- Races where two valid requests together break a rule.

The race tests in `tests/concurrency/` use committed data and force the two requests to overlap, so they fail reliably when a lock is missing instead of depending on timing luck.

The test database is shared, so a session takes a PostgreSQL advisory lock before migrating it. A second `pytest` run started at the same time prints "waiting for another test run to release the test database" and waits up to 300 seconds, then fails with a message naming the lock.

The commit that reformatted the code with `ruff format` is listed in `.git-blame-ignore-revs`. GitHub applies it automatically, and a local `git blame` applies it after `git config blame.ignoreRevsFile .git-blame-ignore-revs`.

### Performance

`scripts/benchmark.py` measures the two performance requirements against its own database (`ticket_service_bench`, created if missing and emptied on each run). It seeds 100,000 tickets, times 300 `GET /tickets` and `GET /tickets/summary` requests across filters, sorts and deep pages, then imports a 10,000-row CSV.

```powershell
.venv\Scripts\python scripts/benchmark.py
```

| Requirement | Target | Measured |
|---|---|---|
| `GET /tickets` at 100,000 rows | p95 under 200 ms | p95 141 ms (p50 55 ms, p99 262 ms) |
| CSV import of 10,000 rows | under 10 s | 1.95 s |

These numbers come from one run on a development laptop, with requests sent in-process, so they include routing, validation, authentication, the ORM and PostgreSQL but not network or server overhead. No indexes beyond the primary and unique keys were needed to meet the targets.

### Quality gates

Every gate lives once in `scripts/repo_checks.py`. The Git hooks and GitHub Actions (`.github/workflows/ci.yml`, plus `.github/workflows/pr-text.yml` for the pull request title, body and branch) both call it, so a commit meets the same rules on a laptop as on GitHub. Run any gate by hand with `.venv\Scripts\python scripts/repo_checks.py <gate>`.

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

The pre-push hook runs every gate even after one fails, so a single run lists everything to fix. It ends with a desktop notification that says whether the push went ahead.

CI runs the tests against a throwaway PostgreSQL service container with a JWT secret generated for that run, and also checks that the migrations match the models. A separate job builds the Docker image, runs the migrations from it against a second throwaway database, and fails unless the container answers `GET /health` with `{"status": "ok"}` as a non-root user. The audit also runs every Monday, because new advisories are published against versions that have not changed.

`--no-verify` skips a hook, but CI runs the same gates, so it only moves the failure to GitHub.

The blocked terms are stored as SHA-256 digests, so the list does not appear in the repository itself. `scripts/repo_checks.py hash-term <word>` prints the digest to add a new one.

### From branch to `main`

1. Push a branch. `.github/workflows/open-pr.yml` opens the pull request, titled after the first commit. The checks run on the push.
2. Someone other than the author reviews the exact commit for security and records the result as a commit status called `Security review`.
3. `.github/workflows/auto-merge.yml` waits for every required check, then rebase-merges. It stops if a check fails, the review is missing or the branch is behind `main`. A new commit needs a new review.

The ruleset on `main` still decides, and nothing bypasses it. Changes to `.github/`, `.githooks/`, `scripts/repo_checks.py`, `mypy.ini` or a gitleaks file are never merged automatically, because they could weaken the checks. Both workflows act only on branches in this repository, never on forks, and use GitHub's built-in token, so no access key is stored. They need **Settings > Actions > General > Allow GitHub Actions to create and approve pull requests**.

ADR 0008 (`docs/adr/0008-merge-reviewed-branches-automatically.md`) explains the choice.

## Security notes

`docs/security.md` has the full threat model, every control and where it lives, a checklist for deploying safely, and the accepted risks. The short version follows.

**Passwords and tokens**

- Passwords are hashed with bcrypt.
- Any password change or deactivation revokes the user's tokens on their next request.
- Reset codes are single-use, expire after 30 minutes, and are stored only as hashes.

**Account privacy**

- Login and password reset never reveal which usernames or email addresses exist, by response or by timing.
- Login and password reset are rate-limited before any password hashing or database lookup. A password change is limited per user after the token check and before the current password is verified, so a stolen token cannot guess it without limit. The import is limited per admin after the token check, and before the CSV is parsed. The per-username and per-email limits stop guessing against one account however many addresses an attacker uses, and they treat unknown and real accounts the same. A global login cap stops a flood of made-up usernames from pushing a real account's count out.

**Access control**

- Roles and ticket ownership are checked on the server for every request.
- Rules that span requests are enforced with database constraints and row locks.

**Input and errors**

- Every request body has a size limit, enforced before the body is read.
- Every input is checked against what PostgreSQL can store, so malformed input is a `422` and never a `500`.
- Errors never echo submitted values or include tracebacks.
- Logs never contain bodies, tokens or query strings.

**Supply chain and secrets**

- Dependencies are audited for known vulnerabilities.
- Secrets are blocked at commit, at push and in CI.

**What a deployment must add**

The API serves plain HTTP. A deployment needs a reverse proxy that terminates TLS, with `FORWARDED_ALLOW_IPS` set to that proxy's address so the per-IP rate limits count real clients. It should run one instance, because the rate-limit counts are kept in each process's memory.

## Limitations

- No frontend. The repository includes a free Render Blueprint (`render.yaml`) and a paid one (`render.production.yaml`), but no hosted instance is linked from this README yet.
- The free deployment sleeps when idle, keeps its database on the public internet behind a password and TLS, and runs migrations at container start. "Free hosting: accepted trade-offs and paid upgrades" lists each trade-off and what the paid Blueprint removes.
- Rate-limit counts live in memory, so they reset on restart (and on the free plan whenever the service sleeps) and are not shared between instances. Both Blueprints therefore run one instance, and scaling out would need a shared store such as Redis.
- On Render the per-IP limits may be forgeable, because Render does not document whether it removes a client's own `X-Forwarded-For` value (see "Deploying to Render").
- Anyone who knows a username can use up its login attempts and keep the owner out for up to 15 minutes at a time.
- `GET /users` returns every account without pagination, which suits a support team's size but would need paging for a much larger user base.
- Reset emails carry a code to submit through the API rather than a link, because there is no frontend for a link to open.
- Tokens are stateless, so a single session cannot be logged out on its own. A password change or deactivation logs out every session, and tokens expire after 60 minutes.

See the "Non-goals" section of `docs/requirements.md` for the full list.

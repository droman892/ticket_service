# ADR 0005: Host on Render, free now and paid when it matters

**Status:** Accepted

## Context

The service runs as a Docker image that takes all of its configuration from environment variables. To be used, it needs a host that runs that image over HTTPS, a PostgreSQL database, and a way to run `python -m alembic upgrade head` before a new version serves traffic.

Today the deployment is a portfolio project with no budget, so it must cost nothing. The same repository must also be ready to run as a production service on paid plans, with no code change, only a different configuration file.

Every platform fact below was checked against the official documentation and pricing pages on 2026-12-08. Free tiers and prices change often, so check them again before deploying.

## Options considered

- **Render.** A Blueprint file in the repository declares the web service, and optionally a database. Render builds the image from the `Dockerfile`, provides managed TLS on an `onrender.com` subdomain and has a free web plan. A Blueprint does not have to be named `render.yaml`, because the dashboard lets you set the Blueprint Path.
- **Fly.io.** Runs the same image and is configured from a file in the repository too. Setup goes through its command-line tool rather than a dashboard, and the database is set up and managed separately from the app's configuration.
- **Azure Container Apps.** Runs the image well and scales to zero, but a working deployment needs several separate resources (a resource group, a container registry, a Container Apps environment and an Azure Database for PostgreSQL server) and their networking. That is far more setup and more to secure than one small API needs.

For the database, Render's free Postgres was rejected because it is deleted 30 days after creation and has no backups. Neon's free plan has no such expiry. Neon does not pause projects for inactivity, and it only suspends the compute after 5 minutes idle.

## Decision

Keep two Render Blueprints that deploy the same image.

- **`render.yaml` (free, deployed now).** A free Render web service with the database on Neon's free plan. `DATABASE_URL` is pasted from Neon as a `sync: false` value.
- **`render.production.yaml` (paid, ready).** A Starter web service (0.5 CPU, 512 MB) and a private Render Postgres database on the Basic-256mb plan. It is created by pointing a new Blueprint at this file.

The free Blueprint works around what the free web plan lacks.

- The free plan has no pre-deploy command, so `dockerCommand` runs the migrations and then starts the server, every time the container starts. Render routes traffic to a new deploy only after `GET /health` answers, so a failed migration keeps the old version serving. The `Dockerfile`'s own `CMD` only serves, and the production Blueprint keeps it.
- The free plan has no shell, so the first admin is created from a developer's machine with `python -m src.cli create-admin` and `DATABASE_URL` set to the Neon URL for that one command.
- Free web services cannot connect out on ports 25, 465 or 587, so `SMTP_PORT` is 2525. Brevo's free plan offers an SMTP relay on that port with a limit of 300 emails a day.

The production Blueprint uses a `preDeployCommand` for migrations, the Render Shell for the first admin, and a database with `ipAllowList: []`, which accepts no connection from the public internet. It runs exactly one instance, because the rate-limit counters live in process memory (ADR 0006).

The code is the same under both. `src/config.py` rewrites a plain `postgresql://` or `postgres://` URL for asyncpg, and it translates Neon's `sslmode=require&channel_binding=require`, which asyncpg rejects, into `ssl=verify-full`.

asyncpg cannot do channel binding, so the certificate and host name are verified instead, against the system trust store. The engine checks each pooled connection before use (`pool_pre_ping`), because Neon closes every connection when it suspends.

Both Blueprints generate `JWT_SECRET` with `generateValue`, a random 256-bit value encoded to 44 characters, which passes the app's 32-character minimum. Both deploy a push only after its CI checks pass (`autoDeployTrigger: checksPass`).

## Consequences

- **Cost.** The free Blueprint costs $0. The production Blueprint costs about $13.30 a month, which is $7 for the Starter service, $6 for Basic-256mb Postgres and $0.30 for 1 GB of storage, on Render's free Hobby workspace.
- **When to switch.** Move to the production Blueprint once real users depend on the service. Specific triggers are a one-minute wait after idle that is no longer acceptable, data that needs a restore window longer than six hours, or a database that must not be reachable from the internet. Switching means creating the production Blueprint, copying the data from Neon with `pg_dump` and `pg_restore`, then deleting the free service.
- **Cold starts on the free setup.** The free web service spins down after 15 minutes without traffic and takes about a minute to wake. Neon's compute suspends after 5 minutes idle and resumes within a few hundred milliseconds. Each wake also runs the migrations, which are a no-op when the schema is current.
- **The free database is on the internet.** Neon's IP Allow is a Scale plan feature, so the free database accepts connections from any address that has the password. TLS is always required, and the app verifies Neon's certificate. The production database accepts no public connections.
- **Free limits.** Neon's free plan gives 100 CU-hours a month per project (about 400 hours of a 0.25 CU compute), 1 GB of storage and a 6-hour restore window. Past the compute limit, Neon suspends the compute until the next month, and the service then answers `503` on `/health`. Render gives 750 free instance hours a month per workspace, may restart a free service at any time, and keeps logs for 7 days on the Hobby workspace.
- **Migrations at start (free only).** Two containers starting at once, during a deploy, could both run the upgrade. Alembic runs each upgrade in one transaction, and the free plan runs one instance, so this is accepted for the free setup only.
- **TLS is handled.** Render terminates TLS at its load balancer, redirects plain HTTP to HTTPS and forwards to the container over HTTP.
- **Rate limiting is in the application.** Render documents no per-route or per-IP rate limiting. The application limits the login, password reset, password change and import routes itself (ADR 0006). On the free plan's 0.1 CPU, bcrypt is slower than on Starter, so logins queue before the global cap of 60 a minute is reached.
- **`GET /health` is public.** Render's health check needs it. It returns a fixed body and holds a database connection only briefly.
- **Secrets are set once.** Render asks for `sync: false` values only when a Blueprint is first created, so later changes are made on the service's Environment page.
- **Lock-in is small.** The image, migrations and settings are the same everywhere. Only the two Blueprint files are specific to Render.

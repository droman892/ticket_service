# Security

This document describes what `ticket_service` protects, against whom, how each control works and where it lives, and which risks are accepted. It reflects the code as it is. Each control in the application has tests that fail if it is removed, and the repository and container controls are checked by the quality gates and CI. The deployment checklist describes what a host must provide, which no test here can check.

## Scope and threat model

The service is a single API used by a small support team. It holds user accounts (with password hashes and email addresses) and tickets (with customer names and hours). The assets worth protecting are, in order, the ability to act as an admin, the integrity of ticket state, account credentials, and customer data.

The attackers considered are these:

- **An anonymous client on the network** who can reach the API. They may guess passwords, probe for accounts, send malformed or oversized input, or try to crash the service.
- **A logged-in agent** who tries to act outside their role. That means editing or reassigning tickets they do not own, reaching admin endpoints, or reopening a closed ticket.
- **A holder of a leaked credential**, such as an old token, a reset code from an old inbox or a password an admin has since changed.
- **Concurrency**, which is not an attacker but produces the same outcome. Two valid requests that race can break a rule that each would respect alone.

Out of scope are a compromised host or database server, a malicious admin (admins are trusted by design), and attacks on the reverse proxy or TLS layer, which this repository does not include.

## Authentication

- **Login** (`POST /auth/login`) returns the same `401` and the same message for an unknown username, a wrong password and a deactivated account (FR1, FR20). When no user matches, the submitted password is still checked against a fixed dummy hash, so response time does not reveal which usernames exist (`src/services/auth_service.py`).
- **Tokens** are HS256 JWTs that expire after 60 minutes. Each one carries the user's `token_version`, and every request reloads the user and rejects the token if the account is inactive or the version has changed (`src/api/deps.py`). A password change, by any path, increments `token_version` in SQL (`apply_password_hash` in `src/services/user_service.py`), so it logs the user out everywhere at once instead of waiting for tokens to expire. Deactivation takes effect on the next request for the same reason.
- **Token parsing fails closed.** `sub`, `ver`, `exp` and `iat` are required claims, and a subject that is not a positive integer within the id column's range is a `401`. A correctly signed but malformed token can therefore never cause a `500`.
- **The signing secret** must be at least 32 characters, and the placeholder from `.env.example` is refused by name, so the app will not start with a guessable key (`src/config.py`). Settings errors never print the submitted values, because a secret that is too short is still a secret.

## Passwords and reset codes

- Passwords are hashed with bcrypt at cost 12. Hashing runs in a worker thread (`hash_password_async`, `verify_password_async` in `src/core/security.py`), because bcrypt on the event loop would stall every other request for the length of each hash.
- bcrypt reads only the first 72 bytes of a password, and bcrypt 5 raises on longer input. New passwords are therefore limited to 72 **bytes**, not characters (`Password` in `src/schemas/common.py`), so 36 accented characters fit and 37 are refused with a `422`. Login truncates an over-long guess instead of raising, so it fails like any other wrong password.
- A password change requires the current password (FR23), so a stolen token alone cannot take over an account. Password changes are also limited per account (FR28), so a stolen token cannot be used to guess the current password without limit.
- Reset codes are 256-bit random values, valid once for 30 minutes, and stored only as SHA-256 hashes, so a leaked database row cannot be redeemed. The request endpoint answers identically whether or not the address belongs to an account, and sends the email after the response, so neither content nor timing reveals which addresses exist. Requesting a new code cancels older ones, and so does an admin email change, password change or deactivation. Redeeming locks the user row and then every unused code for the account in id order, and checks the code again under those locks, so two simultaneous uses of one code cannot both succeed and two confirms of different codes cannot deadlock. ADR 0002 records the design.

## Rate limits

`POST /auth/login`, both password reset endpoints, `POST /auth/change-password` and `POST /tickets/import` are rate-limited inside the application (FR28, ADR 0006). An over-limit request gets `429` with `{"detail": "Too many requests. Try again later."}` and a `Retry-After` header in seconds. The body never names the username or email that was counted.

| Route | Key | Default | Why this number |
|---|---|---|---|
| `POST /auth/login` | client IP | 10 a minute | A person who mistypes a password needs a few tries, and a shared office address still fits a small team. |
| `POST /auth/login` | every client together | 60 a minute | About what a Starter instance can check anyway (a bcrypt check took 0.43 s on a laptop core, and Starter has half a CPU). The free plan's 0.1 CPU checks fewer, so there logins queue before the cap is reached. It caps a flood of made-up usernames from forged addresses. |
| `POST /auth/login` | submitted username | 10 in 15 minutes | About 1,000 guesses a day against one account, whatever addresses they come from. |
| `POST /auth/password-reset/request` | client IP | 10 an hour | Nobody needs more than a few resets, and it slows sending mail to many addresses. |
| `POST /auth/password-reset/request` | submitted email | 5 an hour | Bounds the mail one inbox can receive. Each new code also cancels the last. |
| `POST /auth/password-reset/confirm` | client IP | 10 in 15 minutes | Codes are 256-bit, so this bounds the cost of the password hash a confirm runs, not guessing. |
| `POST /auth/change-password` | authenticated user id | 5 in 15 minutes | A person needs a try or two. A stolen token gets about 20 guesses at the current password in its 60-minute life instead of thousands. |
| `POST /tickets/import` | admin's user id | 10 an hour | Each import can be 5 MB of parsing and writes, and an admin rarely needs more than a few. |

Each limit is one setting (`RATE_LIMIT_LOGIN_IP` and so on, in `.env.example`), written as `COUNT/WINDOW` such as `10/15m`, and a malformed value stops the app at startup.

- **Checked before the expensive work.** The login and reset limits run before the database lookup and the password hash, so a limited request costs almost nothing. The password change limit is keyed on the account, so it runs after the token check and before the current password is verified. The import limit is keyed on the admin, so it runs after the token check, which loads the user from the database, and after the role check. By then the multipart upload has also been received and parsed into a temporary file (the body limit caps it at 5 MB), but the CSV has not been parsed and no ticket has been read or written.
- **No enumeration.** The username and email limits count whatever was submitted, before the account is looked up, so an unknown name and a real one are counted in exactly the same way, and a `429` for either has the same body. A successful login clears that username's count, so the owner's own logins never shorten an attacker's `Retry-After` or bring a `429` early. The email is counted after the schema trims and lowercases it, as it is stored. The username is counted exactly as sent, because login matches it exactly.
- **The address is checked first.** Login checks the address, then the global count, then the username. The reset request checks the address, then the email. A request refused by one check is not counted by the later ones, so a client that has used up its per-IP limit cannot lock an account faster than that limit allows. It is still counted by the checks it passed.
- **IPv6 by prefix.** An IPv6 client is counted by its /64 prefix, because one subscriber is usually given a whole /64 and could otherwise use a new address for every request. IPv4 addresses count as themselves.
- **Fixed windows in memory.** Each key's window starts at its first counted request, and a refused request does not extend it. Keys are kept as 16-byte hashes, expired ones are dropped on every check, and each limiter holds at most 50,000 keys. A full limiter drops the open window closest to ending and never one that has reached its limit, so a flood of made-up names cannot reset a victim's count. When every window has reached its limit, new keys are refused until one ends.

### Client address behind Render's proxy

The app takes the client address from `request.client` and never reads `X-Forwarded-For` itself. Uvicorn sets that address. It replaces the connection's address with an `X-Forwarded-For` entry only when the connecting peer is listed in `FORWARDED_ALLOW_IPS` (default `127.0.0.1,::1`).

On Render every connection comes from Render's proxy, whose addresses are not published, so `render.yaml` sets `FORWARDED_ALLOW_IPS="*"`. Uvicorn then takes the leftmost entry, which Render says is the real client. Render's documentation does not say whether a value the client sends itself is removed first, and one user has reported that it is not. The per-IP limits must therefore be assumed forgeable on Render. The real defence is the per-username and per-email limits, which do not depend on the address, together with the global login cap, which stops forged addresses from pushing a victim's login count out. ADR 0006 records the options and a check to run after deploying.

Anywhere else, set `FORWARDED_ALLOW_IPS` to the proxy's own address, so Uvicorn takes the rightmost entry the proxy added and a client cannot choose its address. Never set it to `*` on a server that clients can reach directly.

## Authorization

- Roles are checked on the server for every protected route. The whole `/users` router requires an admin, and the CSV import requires an admin on the route itself. `GET /agents` is open to every logged-in user and returns no email address.
- An agent may edit only tickets assigned to them, may assign a new ticket only to themselves, and can never reassign one. Admins can edit and reassign any ticket.
- A closed ticket is immutable for everyone, admins included. The lifecycle rules live in one pure module (`src/services/ticket_lifecycle.py`) that `PATCH`, the resolution endpoint and the CSV import all share, so no path can skip them.
- The last active admin cannot be deactivated or demoted, because there is no other way to create an admin through the API. New tickets cannot be assigned to a deactivated agent.

**Accepted decision.** An agent who still holds tickets can be promoted to admin, and those tickets then belong to an admin. Blocking the promotion was rejected because closed tickets can never be reassigned, so the block could be permanent. Assignment checks that the assignee is an active agent at the moment of assignment only.

## Calls from web pages

Browsers refuse to let a page on one address read answers from another unless the server allows it. `CORS_ALLOWED_ORIGINS` lists the exact addresses that may, and it is empty by default. Startup fails on a wildcard, on anything that is not a plain origin, and on `http` outside the local machine. Only the methods and headers the API uses are allowed, and credentials are not, because the API never uses cookies.

This protects users of a browser. It is not access control, because any program that is not a browser ignores it. Every route still checks the token and the role.

A `500` is sent from outside this check, so a page on an allowed address sees it as a failed connection rather than a readable answer. ADR 0007 records the options.

## Input handling

Every value that reaches PostgreSQL is checked against what PostgreSQL and the driver can actually accept, so bad input is a `422` that names the field rather than a `500` from deep in the stack. The shared types are in `src/schemas/common.py`.

- **Integer ids** are bounded to the `INTEGER` column range in paths, query strings and bodies, and the page number is bounded so its SQL `OFFSET` cannot overflow.
- **NUL characters**, which PostgreSQL text cannot store or compare, are rejected in every request body field (through the `RequestModel` base class) and every query or path value (through an app-wide dependency), so a new field cannot forget the check.
- **Text** is stripped before length checks, and a value that is only whitespace is refused where text is required.
- **Validation errors never echo the submitted value**, so a rejected password cannot appear in a response or in any log that records responses.
- **SQL** is built only through SQLAlchemy with bound parameters. Sort columns come from a fixed allow-list, not from the request.

## Request size and the CSV import

- Every request body is capped by `src/api/body_limit.py` before it is read. The default is 1 MB, and the import route declares its own 5 MB allowance. An oversized `Content-Length` is refused before authentication and before any of the body is read, a chunked body is cut off as soon as it passes the limit, and any response sent with body still unread closes the connection instead of draining it.
- The import decodes UTF-8 (with or without Excel's byte-order mark), rejects a file containing a NUL byte, rejects a row whose value count differs from the header (an unquoted comma would otherwise shift every later field), and validates each row with the same rules as `POST /tickets`. It reports every skipped row with a reason, and either commits every valid row or none.
- The import creates tickets and never exports them, so spreadsheet formula injection does not apply here.

## Data integrity under concurrency

Rules that are checked before a write must still hold when the write happens. Each case below was reproduced as a failing test with two overlapping requests before it was fixed, and those tests are in `tests/concurrency/`.

- Every ticket write locks the ticket row (`SELECT ... FOR UPDATE`) before checking ownership and lifecycle. Without it, two contradictory resolution decisions could both apply and a closed ticket could reopen, and an agent's edit could land after the ticket was reassigned away from them.
- Imports in update mode lock the rows they change in a fixed order, and insert in `ticket_id` order, so overlapping imports wait for each other instead of deadlocking.
- Admin removals are serialized with a transaction-scoped advisory lock, so two admins demoting each other cannot leave zero admins. ADR 0004 explains the lock order and why it cannot deadlock.
- Uniqueness (usernames, emails, ticket ids) is enforced by database constraints, not by a check before the insert, and the resulting conflict is a `409`.

## Errors and logging

- Every error response is JSON. An unhandled error returns `{"detail": "Internal server error"}` with no exception text or traceback, and carries an `X-Request-ID` header.
- The service writes one JSON log line per request with the request id, method, path, status, latency, and the caller's user id and role when authenticated (`src/api/request_log.py`). The query string, headers and bodies are never logged, because they carry customer names, bearer tokens, passwords and reset codes. A CSV import also logs its row counts, but not its row errors, which quote values from the file.
- An unhandled error is logged once, with its traceback, under the same request id, so a user who reports the id from the `500` leads straight to the cause. The server's own second copy of it is dropped.
- The database engine runs with `hide_parameters=True`, so a database error in the log never includes bound values such as password hashes or reset-code hashes.
- A request id sent by a proxy in `X-Request-ID` is reused only if it is 1 to 64 characters of letters, digits, `.`, `_` or `-`, so a client cannot inject quotes or line breaks into logs or headers.
- `GET /health` returns a fixed body. It never names the database host or the driver error, and its log line records only the exception type.

## Secrets and configuration

- All configuration comes from environment variables (see `.env.example`). `.env` is ignored by Git and by the Docker build context.
- The Git hooks and CI block commits that contain keys, tokens, credentials in URLs or secret files, and CI runs gitleaks over the whole history. CI generates a throwaway JWT secret for each run.
- The container image contains no configuration or secrets, runs as an unprivileged user (uid 10001), and checks its own health through `GET /health`. CI builds it on every push and every pull request, and fails if it runs as root.

## Dependencies

`pip-audit` checks every dependency against the PyPI and OSV advisory databases in CI, before every push, and every Monday. Any finding fails the check. An advisory can be accepted only by listing it in `scripts/repo_checks.py` with a reason and a date to revisit. CI actions are pinned to commit SHAs, and every workflow token is read-only, except in the two that open and merge pull requests (ADR 0008). Those check out no code and use no outside actions.

## Deploying it safely

The application expects a reverse proxy in front of it, and several controls depend on that proxy. A deployment should do all of the following.

- Terminate TLS at the proxy and serve the API only over HTTPS. Bearer tokens and passwords cross the wire in every login and request, so plain HTTP is acceptable only on a developer's own machine.
- Set `FORWARDED_ALLOW_IPS` to the proxy's address, so the application's per-IP rate limits see the real client. Without it, every client shares the proxy's address and one count. Run a single instance, or add a shared store, because each process keeps its own counts.
- Keep `GET /health` reachable only from the internal network or rate-limit it, because each call briefly takes a database connection.
- Use lingering close (the nginx default), so a client that is cut off with `413` receives the response instead of a connection reset.
- Generate the JWT secret with `python -c "import secrets; print(secrets.token_urlsafe(48))"`, store it in the platform's secret store, and rotate it if it may have leaked. Rotation logs every user out.
- Use a real SMTP provider with `SMTP_STARTTLS=true` and credentials. The defaults point at the local Mailpit container.

### On Render

Two Blueprints deploy the same image to Render (ADR 0005). `render.yaml` is the free setup, with the database on Neon's free plan, and `render.production.yaml` is the paid setup, with a Render Postgres database. These notes reflect Render's and Neon's documentation as checked on 2026-12-08.

**Both setups.** Render terminates TLS and redirects HTTP to HTTPS. Render generates `JWT_SECRET`, and the SMTP credentials are entered in its dashboard rather than in the repository. Each runs one instance, so the in-memory rate-limit counts are complete.

Render offers no per-route rate limiting, so the application's own limits are the only ones. Both Blueprints set `FORWARDED_ALLOW_IPS="*"`, because Render's proxy addresses are not published, so the per-IP limits may be forgeable there (see "Client address behind Render's proxy"). The per-username and per-email limits do not depend on the address.

One item above is not met in either setup. `GET /health` is public, because Render's health check calls it.

**Free setup (`render.yaml`).** The database is reachable from the public internet. Neon's IP Allow is a Scale plan feature, so the free database accepts a connection from any address that presents the right password. Neon refuses connections without TLS, and the app turns Neon's `sslmode=require&channel_binding=require` into `ssl=verify-full`, so it checks Neon's certificate and host name against the system trust store.

asyncpg cannot do channel binding, and the certificate check gives the protection against a man in the middle that channel binding would. The database password is generated by Neon and lives only in Render's environment and in the Neon console. Anyone who obtains it can read and change all data, so treat it like `JWT_SECRET`.

The free setup has more gaps. Rate-limit counts reset whenever the service sleeps, the restore window is 6 hours, and the first admin is created from a developer's machine, which briefly holds the database URL in an environment variable.

**Production setup (`render.production.yaml`).** The database accepts no connections from the public internet (`ipAllowList: []`), and the web service reaches it over Render's private network. Migrations run in a pre-deploy step, and the first admin is created in the Render Shell, so the database URL never leaves Render.

**Outgoing mail.** Free Render services cannot connect out on ports 25, 465 or 587, so the free Blueprint sends mail on port 2525 with STARTTLS. If the provider does not offer STARTTLS there, sending fails rather than falling back to plain text, because the app calls STARTTLS before logging in. STARTTLS checks the mail server's certificate and host name against the system trust store, so a server in the network path cannot pose as the provider and read the SMTP key or a reset code.

## Accepted risks and known gaps

- **Rate limits are per process.** Counts live in memory, reset on restart and are not shared between instances. That suits the single Render instance, although on the free plan every spin-down also resets them. Scaling out would need a shared store such as Redis.
- **The free deployment's database is on the internet.** See "On Render". Its only protections are the password and TLS.
- **Per-IP limits may be forgeable on Render.** See "Client address behind Render's proxy". A client that can choose its address can try one common password against many usernames, limited by the global cap of 60 logins a minute and each username's own limit.
- **Anyone can hold up logins for everyone.** A client that sends 60 logins a minute uses up the global cap, and other logins are refused until the minute ends. A client that can forge addresses can also fill the per-IP table with addresses at their limit, which refuses logins from every new address until those windows end. Without these limits the same traffic would queue behind bcrypt and slow every login instead.
- **Account lockout.** Anyone who knows a username can use up its 10 login attempts and keep the owner out for up to 15 minutes at a time. Counting only failed logins was rejected, because parallel requests could all pass the check before any failure was recorded.
- **Reset requests show recent use.** The per-email count is never cleared, because no reset request proves who sent it. An early `429` or a short `Retry-After` for an address shows that someone requested a reset for it within the last hour, though not who, and not whether an account uses it.
- **The per-email limit can be flushed before it is reached.** Reset requests have no global cap, so a client with forged addresses could send enough made-up emails to push out a victim's open window and send a few more emails to that inbox. A window at its limit is never pushed out. Filling the whole table with windows at their limit would refuse reset requests for new addresses until windows end.
- **No token revocation list.** Logging out of one device is not possible, because tokens are stateless. A password change or deactivation revokes all of a user's tokens, and every token expires within 60 minutes.
- **One shared signing key.** Anyone with `JWT_SECRET` can mint an admin token. It must be treated like the database password.
- **The import's size allowance applies before authentication**, so an anonymous client can make the server read up to 5 MB on `POST /tickets/import`. The import's rate limit is keyed on the admin and cannot apply to an anonymous caller, so only a proxy in front can limit this. Render's own denial-of-service protection is the mitigation there.
- **Admins are fully trusted.** There is no audit trail of admin actions beyond the request log and the stored resolution decisions.
- **No independent review.** The controls above are tested, including by removing each guard and checking that the suite fails, but no one outside the project has reviewed them.

# Requirements — ticket_service

Status: locked. The implementation follows this specification. Revised 2026-11-15 for the expanded ticket lifecycle and the CSV import modes (see `docs/adr/0003-expanded-ticket-lifecycle.md`). Revised 2026-12-06 for the request body limit, the hours digit cap, the health check, admin-removal locking (see `docs/adr/0004-admin-removal-locking.md`) and password changes that race another change to the same account (FR23, FR25). Revised again 2026-12-06 so admin email changes, admin password changes and deactivations cancel unused reset codes (FR24, FR26). Revised 2026-12-08, after v1 was locked, for two additions that v1 had listed as non-goals. Two Render Blueprints (`render.yaml` for free plans with Neon, `render.production.yaml` for paid plans, see `docs/adr/0005-host-on-render.md`) deploy the service to the cloud, and rate limits (FR28, see `docs/adr/0006-rate-limits-and-client-address.md`) protect it there, because nothing in front of it limits requests. Revised 2026-12-24 for the web portal, which needs agent names (FR29) and calls from a browser (FR30, see `docs/adr/0007-allow-named-websites.md`). Revised 2026-12-26 so the agent list is limited to agents and admins by name, before any other role exists (FR29).

## Decisions already locked in

- Roles: `agent`, `admin`. No public signup — admins create/manage all user accounts.
- Tickets have an `assigned_agent_id`. An agent may only edit tickets assigned to them; an admin may edit or reassign any ticket.
- `tickets.id` is a surrogate primary key (DB-generated). `ticket_id` (the 9-digit business identifier from csv_extractor) is a separate unique, indexed column.
- CSV bulk import has two modes. In `create` mode (the default), a row whose `ticket_id` already exists is skipped and reported, and the existing row is never overwritten. In `update` mode, such a row overwrites the existing ticket, but only where the ticket lifecycle allows the row's status.
- Ticket fields carried over from csv_extractor: `ticket_id`, `customer`, `priority`, `status`, `hours` — same validation rules as `csv_extractor/src/processing/rules.py` (9-digit ticket_id, customer up to 30 chars, priority in low/medium/high, hours 0.5–40 in steps of 0.5, with at most 8 significant digits). Status is the exception, because this service has its own lifecycle (see "Ticket lifecycle") and no longer uses csv_extractor's three values.
- Create/update responses return the full ticket object (not just an id).
- CSV import is admin-only.
- A ticket can be created unassigned (`assigned_agent_id = null`); assignment can happen later via an admin update.
- An admin sets a new user's initial password and email address directly on creation. There is no invite flow. Email is used only to deliver password reset codes (FR24).
- Once a ticket is `closed`, it is 100% immutable — no field, including `assigned_agent_id`, can change again, for anyone, including admins.
- Bearer tokens expire after a fixed 60-minute TTL; there is no refresh-token flow in v1 — re-login on expiry.
- CSV import file size cap is 5 MB.
- Every other request body is capped at 1 MB, before authentication. A route that reads a larger body fails `413` and the connection is closed. A route that never reads its body (`GET /health`, a 404, a 405) answers normally, and closes the connection instead of reading the unread body, so no route can be made to read an arbitrarily large body.
- Users (agents and admins) can never be deleted, only deactivated/reactivated — no delete endpoint exists for users in v1.
- A deactivated agent's tickets stay assigned to them (frozen, not auto-reassigned) until an admin manually reassigns them.

## 1. Users

### Agent
- **See:** All tickets (locked decision). All other agent accounts' names for assignment purposes, but not their credentials.
- **Do:** Edit (status, priority, customer, hours) only tickets where `assigned_agent_id` is their own id, and record the customer's accept/reject decision on those tickets once resolved. Create a new ticket, assigned or unassigned. List/filter/sort/paginate all tickets. Call the summary endpoint. View their own user profile.
- **NOT do:**
  - Edit or reassign a ticket assigned to another agent, or an unassigned ticket, until an admin assigns it to them.
  - Edit any field of a `closed` ticket, ever.
  - Create, edit, deactivate, or delete any user account, including their own. The one exception is changing their own password (FR23, FR24).
  - Change their own role.
  - Bulk-import CSVs (admin-only, confirmed).
  - Reassign a ticket to a different agent (reassignment is an admin action).
  - See other agents' auth data (password hash, tokens).

### Admin
- **See:** All tickets, all user accounts (including deactivated ones).
- **Do:** Edit or reassign any ticket regardless of assignment. Create, update, deactivate user accounts (agent or admin). Bulk-import CSVs. Everything an agent can do.
- **NOT do:**
  - Hard-delete a ticket or a user account (no delete endpoint at all in v1 — see Non-goals).
  - Edit any field of a `closed` ticket, or reassign one — closed is terminal for everyone, no admin override.
  - Bypass field-level validation rules (9-digit `ticket_id`, enum values, etc.) even as admin — validation is not a permission, it's data integrity.
  - Impersonate another user (log in *as* them) — out of scope for v1.

## 2. Use cases

1. **Login.** A user submits credentials (username/email + password); on success they receive a bearer token; on failure they get a generic 401 (no "user not found" vs "wrong password" distinction, to avoid leaking which accounts exist).
2. **Agent creates a ticket.** An agent submits `ticket_id, customer, priority, hours`. The ticket is validated against the shared rules, created with `status=new`, and returned in full. Sending any other status fails `422`.
3. **Agent works and resolves their own ticket.** An agent moves a ticket they're assigned to from `open` to `in_progress`, then to `awaiting_customer` while waiting on a reply, then to `resolved`. The customer confirms the fix, the agent records that acceptance, and the ticket is closed.
4. **Agent tries to touch someone else's ticket.** An agent attempts to update a ticket assigned to a different agent. Request is rejected with 403, ticket is unchanged.
5. **Agent tries to reopen a closed ticket.** An agent attempts to move a `closed` ticket back to `open` or `in_progress`. Request is rejected with 409 (conflict with current state), ticket is unchanged.
6. **Admin creates a user.** An admin submits a new username, email address, role (`agent`/`admin`), and initial password. The account is created and can log in immediately.
7. **Admin deactivates an agent.** An admin deactivates an agent who has 12 assigned tickets. The agent can no longer log in; their existing tickets remain assigned to them (read-only via that agent) until an admin reassigns them (see FR21).
8. **Admin reassigns a ticket.** An admin moves a ticket from one agent to another; the new agent can now edit it, the old agent can no longer.
9. **Admin bulk-imports a CSV.** An admin uploads a CSV of tickets. Every row is validated. New tickets (which must have status `new`) are inserted. In `create` mode a row for an existing ticket is skipped, and in `update` mode it overwrites that ticket if the lifecycle allows its status. Rows that fail any rule are skipped and reported individually, with counts and a per-row reason for every skipped row.
10. **Anyone gets a summary.** A logged-in user (agent or admin) requests ticket counts grouped by status, priority, and customer, for all tickets they can see.
11. **Agent lists/filters their queue.** An agent requests page 1 of tickets filtered to `status=open`, sorted by `priority` descending, to triage their day.
12. **Ops health check.** An unauthenticated monitoring probe hits a health endpoint and gets a fast 200 confirming the API and DB connection are alive.
13. **User changes their password.** A logged-in agent or admin submits their current password and a new one. The password changes, and every token they hold (including the one used for the request) stops working, so they log in again.
14. **User forgot their password.** A user submits their email address and receives a one-time reset code by email. They send the code with a new password, the password changes, and any tokens they still hold stop working.
15. **Customer rejects a resolution.** A ticket is `resolved`, but the customer reports that the fix did not work. The agent records a rejection with a note saying what still fails. The ticket returns to `in_progress`, and the note is kept with the ticket's resolution history.

## 3. Functional requirements

### Ticket lifecycle
- Status values, in lifecycle order: `new`, `open`, `in_progress`, `awaiting_customer`, `on_hold`, `resolved`, `closed`.
  - `new`: the ticket has just arrived and no agent has claimed it.
  - `open`: an agent is assigned and is reviewing the issue.
  - `in_progress`: the agent is investigating or working on a fix.
  - `awaiting_customer`: the agent has replied and is waiting on the customer.
  - `on_hold`: the issue is blocked on an external team, vendor or dependency.
  - `resolved`: the agent believes the issue is fixed and is waiting for the customer to confirm.
  - `closed`: the ticket is permanently finished and locked.
- Every ticket starts as `new`, whether created through `POST /tickets` or a CSV import.
- Allowed transitions through an ordinary update (`PATCH` or an `update`-mode import) are `new -> open`, `open ->` any of the three working statuses (`in_progress`, `awaiting_customer`, `on_hold`), any working status `->` any other working status, and any working status `-> resolved`. Every other move fails `409`. Moving backwards (for example `in_progress -> open`) and skipping a step (for example `new -> in_progress` or `open -> resolved`) are both disallowed.
- Sending the ticket's current status again is allowed and changes nothing, so a client can resend a whole ticket to change one field.
- A `resolved` ticket leaves that status only through a resolution decision (FR27). An accepted resolution moves it to `closed`. A rejected one moves it back to `in_progress` and must include a note explaining what still fails. Every decision is stored with who made it and when.
- Every status after `new` means an agent has claimed the ticket. Moving to `open` fails `409` unless the ticket has an `assigned_agent_id` (or the same request assigns one), and a ticket past `new` cannot be unassigned.
- Disallowed: any transition *out of* `closed`. Once closed, status is terminal for everyone, including admins — if a ticket was closed by mistake, that's a data-correction problem, not a workflow one, and it's out of scope for v1 (see Non-goals). This keeps "closed" an honest audit signal.
- Once `closed`, the ticket is 100% immutable — no field, including `assigned_agent_id`, can change again, for anyone, including admins. There is no admin override.
- `priority`, `customer`, `hours`, and `assigned_agent_id` remain editable while a ticket is `open` or `in_progress`, by whoever is authorized to edit it (the assigned agent for their own fields, an admin for anything including reassignment).

### Auth
1. `POST /auth/login` accepts username + password; returns a bearer token on success, `401` on any failure (bad username or bad password — same response either way).
2. Every non-health endpoint requires a valid bearer token; a missing/invalid/expired token returns `401`.
3. An authenticated request to an endpoint the caller's role doesn't permit returns `403`.
4. Tokens expire after a fixed 60-minute TTL; there is no refresh-token flow in v1 (re-login on expiry).

### Tickets
5. `POST /tickets` creates a ticket with `status=new`. The request fails `422` with field-level errors if any field violates the shared validation rules (9-digit `ticket_id`, `customer` ≤30 chars, `priority` in low/medium/high, `hours` 0.5–40 in 0.5 steps and at most 8 significant digits, trailing zeros included), or if `status` is sent with any value other than `new`.
6. `POST /tickets` with a `ticket_id` that already exists fails `409`.
7. `PATCH /tickets/{id}` by an agent whose id ≠ `assigned_agent_id` fails `403`.
8. `PATCH /tickets/{id}` attempting a disallowed status transition (see lifecycle) fails `409`.
9. `PATCH /tickets/{id}` on a `closed` ticket, by anyone, for any field, fails `409` — closed tickets have no admin override.
10. Successful `POST`/`PATCH` returns the full ticket object, `200`/`201`.
11. `GET /tickets` supports filtering and sorting on every column except `id` (`ticket_id`, `customer`, `priority`, `status`, `hours`, `assigned_agent_id`, timestamps). The `hours` filter uses the same rules as ticket hours, so a value outside 0.5–40, off a 0.5 step or over 8 significant digits fails `422` rather than returning an empty page.
12. `GET /tickets` pagination defaults to page size 30, accepts a `page_size` up to 100; a `page_size` above 100 fails `422` (not silently clamped, so a caller's bug is visible).

### Import
13. `POST /tickets/import` (admin-only) accepts a CSV, max size 5 MB — large enough for tens of thousands of rows, small enough to validate synchronously without a background job.
14. `POST /tickets/import` takes `mode=create` (the default) or `mode=update`, and any other value fails `422`. Each row's fields are validated with the same rules as ticket creation, and `status` is required. A row for a new `ticket_id` is inserted only if its status is `new`. In `create` mode, a row whose `ticket_id` already exists in the DB is skipped as a conflict. In `update` mode, it overwrites that ticket's `customer`, `priority`, `hours` and `status`, but only if the lifecycle allows the status move (so a closed ticket, or a resolved ticket that would need a resolution decision, is skipped). `assigned_agent_id` is not a CSV column and is never changed by an import. When a `ticket_id` appears in several rows, the first row that passes every rule is used and later rows are skipped with a reason naming that row.
15. The import response is a single JSON body, HTTP status `200`, reporting: total rows read, count inserted, count updated, count skipped, and a list of `{row_number, ticket_id, reason}` for every skipped row (`row_number` is the spreadsheet row, counting the header as row 1, and `reason` is plain English rather than a regex or type name) — never a bare pass/fail for the whole file, since partial success is the normal case. The one exception is `409`, returned only when other requests keep creating tickets from the same file while it imports, after the import has retried and still cannot finish. Nothing is written in that case, so the admin can safely retry.
16. An import file that fails to parse as CSV at all (bad structure, wrong headers) fails the whole request `422` before any rows are inserted.

### Resolutions
27. `POST /tickets/{id}/resolution` takes `decision` (`accepted` or `rejected`) and a `note`. The note is required, and must not be blank, when rejecting (`422` otherwise). The same users who may edit the ticket may record a decision (FR7). A decision on a ticket that is not `resolved` fails `409`. Success stores the decision with who made it and returns the full ticket, now `closed` (accepted) or `in_progress` (rejected).

### Summaries
17. `GET /tickets/summary` (both roles — §1 confirms both see all tickets) returns counts grouped by `status`, by `priority`, and by `customer`, computed over every ticket the caller can see. Since both roles currently see all tickets, agent and admin summaries are identical in v1; add a `?scope=mine` param later if agent-scoped summaries become a real need.

### Users
18. `POST /users` (admin-only) creates a user with username, password, role; fails `409` on duplicate username or email. `email` is required, stored lowercased, and unique regardless of case. `GET /users` (admin-only) lists every account, including deactivated ones, ordered by `id` and without pagination, since a support team's user count stays small.
19. `PATCH /users/{id}` (admin-only) can change role, email or password, or deactivate/reactivate a user. An email change, a password change or a deactivation cancels the account's unused reset codes in the same transaction (FR24), and a change refused because it would remove the last admin undoes that too. There is no `DELETE /users/{id}` endpoint — accounts are deactivated, never removed, so ticket history always resolves to a real (if inactive) account. A change that would leave no active admin (demoting or deactivating the last one) fails `409`, including when two such changes race (see `docs/adr/0004-admin-removal-locking.md`).
20. A deactivated user's login attempt fails `401` (same generic message as bad credentials, not "account disabled" — avoid confirming account existence/state to a caller who may not still be authorized).
21. A deactivated agent's existing tickets are **not** reassigned automatically; they remain assigned to that agent (queryable, visible in summaries) but are effectively frozen since the agent can no longer log in to edit them — an admin can still reassign or edit them (see §2 use case 7).

### Health/ops
22. `GET /health` requires no auth and runs `SELECT 1` against the database with a 2-second limit that covers connecting as well as the query. It returns `200` with `{"status": "ok"}` when the database answers in time, and `503` with `{"status": "unavailable", "detail": "Database check failed"}` when it is unreachable, fails, or is too slow. The `503` body never says why the check failed, so it cannot reveal hostnames, driver messages or versions, and the reason goes to the server log as the exception type only. Both responses send `Cache-Control: no-store`. The probe gives up its connection before the response is sent. On success it returns the connection to the pool, and on a timeout it aborts the connection rather than wait on a database that has stopped answering.

### Passwords
23. `POST /auth/change-password` (any logged-in user) takes `current_password` and `new_password`. A wrong current password fails `400` and changes nothing, so a stolen token alone cannot take over an account. Another change that stops the caller's token being accepted (a password change by the user, an admin or a reset code, or a deactivation) and that commits after the request authenticated, but before the change locks the user row, makes the request fail `401` and keeps the other change. A wrong current password also fails `401` rather than `400` when such a change is found right after the password check, because the caller may have sent the password that is current now. An admin change or a deactivation that arrives after the lock waits for this change to commit and then applies on top. A reset confirm that arrives then also waits and then replaces this change, because a self-service change does not cancel unused reset codes (FR24). A second self-service change that arrives then fails `401`, because this change has revoked its token (see `docs/adr/0002-password-changes-and-email-reset.md`). Success returns `204`.
24. `POST /auth/password-reset/request` (no auth) takes an `email` and always returns `202` with the same body, whether or not an active account uses that address, so the endpoint cannot be used to discover accounts. When one does, a single-use code valid for 30 minutes is emailed to it, and any earlier unused code for that account stops working. Two requests for one account that arrive together still leave one working code. Every unused code for an account also stops working, in the same transaction, when an admin changes its email, sets its password or deactivates it (FR19). A code that was sent to an inbox which has since been replaced or compromised therefore cannot undo the change, and it does not work again after a reactivation. A self-service change (FR23) leaves unused codes working. Otherwise whoever knows the old password could keep changing it and stop the owner from ever completing a reset. A request that found the account by an address an admin replaces before the code is stored sends no code.
25. `POST /auth/password-reset/confirm` (no auth) takes the `code` and a `new_password`. An unknown, expired, already used, or deactivated-account code fails `400` with one generic message, including when the deactivation commits while the request runs. Success returns `204`. Only a hash of each code is stored.
26. Any password change (FR19 by an admin, FR23, FR25) invalidates every token issued to that user before the change. Tokens carry the user's `token_version`, and a change increments it. An admin password change also cancels every unused reset code for that user, and a self-service change does not (FR24).

### Rate limits (added after v1 was locked)
28. `POST /auth/login`, `POST /auth/password-reset/request`, `POST /auth/password-reset/confirm`, `POST /auth/change-password` and `POST /tickets/import` are rate-limited. Login is counted per client IP, then once in a global count across all clients, then per submitted username. The reset request is counted per client IP, then per submitted email (trimmed and lowercased, as stored). The reset confirm is counted per client IP, the password change per authenticated user, and the import per admin. An IPv6 client is counted by its /64 prefix. A request over any of its limits fails `429` with `{"detail": "Too many requests. Try again later."}` and a `Retry-After` header giving the whole seconds until it may be retried. The body never contains the submitted username or email. The login and reset checks run before any password hashing or database lookup. The password change check runs after the token check and before the current password is verified. The import check runs after the token and role check, and before the CSV is parsed. A refused request is not counted against the limit that refused it, nor by any check after it, but it stays counted by the checks it passed, so the address is always counted first. A successful login clears the count for that username. The username and email limits count every submitted value the same way whether or not an account uses it, so a `429` cannot reveal which accounts exist. When a limiter's table is full, a count that has reached its limit is never dropped to make room. Each limit is a setting written `COUNT/WINDOW`, and a malformed one stops the app at startup. Counts are kept in memory per process and reset on restart.

### Web portal support (added after v1 was locked)
29. `GET /agents` (agents and admins only) lists every agent as `{id, username, is_active}`, ordered by username and without pagination. Deactivated agents are included, because their tickets stay assigned to them (FR21). It returns no email address, role or timestamp. Admin accounts are not listed, so a ticket whose agent was later promoted shows an id that is not in the list.
30. A page on an address listed in `CORS_ALLOWED_ORIGINS` may call the API from a browser and read the `Retry-After` and `X-Request-ID` headers. The list is empty by default. An entry that is not an exact origin, uses a wildcard, or uses `http` anywhere but the local machine stops the app at startup.

## 4. Non-functional requirements

- **Performance:** `GET /tickets` (paginated, filtered) returns in under 200ms at p95 against a 100,000-row table on local dev hardware, measured with a small `pytest` benchmark or a scripted `httpx` loop timing N requests — not a guess, an actual number captured once the schema and indexes exist. CSV import of 10,000 rows completes in under 10 seconds synchronously.
- **Reliability/error handling:** every error response uses one consistent JSON shape (`{"detail": ..., "errors": [...]}` for validation, else `{"detail": ...}`). Each validation entry is `{field, location, message}`, where `location` is `body`, `query`, `path` or `file`, and it never echoes the submitted value, so a rejected password cannot appear in a response. A `409` also uses `errors`, listing each conflicting field as `{field, value}` plus `existing_id` when the caller can already see that resource. Tickets include it, because every user can list all tickets. User accounts never do, so a conflict names only the clashing field. CSV import is transactional per batch — either all validated rows for that request are committed, or none are, on an unexpected failure mid-import (a DB error, not a row-validation failure, which is expected and reported per-row per FR15). No endpoint should be able to leave the DB in a state where a ticket exists without a valid `assigned_agent_id` reference or an invalid enum value — enforced by DB constraints, not just app-level validation, since app bugs shouldn't be able to corrupt data.
- **Security (headline, with the full detail in `docs/security.md`):** passwords hashed with a modern algorithm (bcrypt or argon2), never logged or returned in any response. All DB access through parameterized queries/ORM — no string-built SQL. Role checks enforced server-side on every protected endpoint, not just hidden in UI (n/a here, but stated for the record). Bearer tokens only over HTTPS in any real deployment (local dev over HTTP is acceptable and should be called out as a documented gap, not a silent one).
- **Observability:** structured (JSON) logs per request capturing timestamp, request id, method+path, caller user id and role (never password/token), status code, and latency. Import requests additionally log row counts (inserted/skipped) so an admin can audit an import after the fact without re-parsing the response body.
- **Maintainability:** layered structure mirroring `csv_extractor`'s split (routers/services/repositories or equivalent), type hints throughout, the shared validation rules kept in one module rather than duplicated between the ticket-create path and the CSV-import path (same reasoning as `csv_extractor`'s `rules.py`).

## 5. Acceptance criteria

1. **Agent cannot edit another agent's ticket (FR7).**
   *Given* agent A is authenticated and ticket 100 has `assigned_agent_id = B`,
   *when* A sends `PATCH /tickets/100` with any field change,
   *then* the response is `403` and ticket 100 is unchanged in the DB.

2. **Closed ticket cannot be reopened (FR8/FR9, locked decision).**
   *Given* ticket 100 has `status=closed`,
   *when* any agent or admin sends `PATCH /tickets/100` with `status=open` or `status=in_progress`,
   *then* the response is `409` and the ticket's status is still `closed`.

3. **CSV import in `create` mode skips a duplicate `ticket_id` without touching the existing row (locked decision).**
   *Given* ticket `123456789` already exists in the DB with `customer="Acme"`,
   *when* an admin imports a CSV in the default `create` mode containing a row with `ticket_id=123456789, customer="Other Co"`,
   *then* the response reports that row as skipped with reason `"duplicate ticket_id"`, no new row is inserted, and the existing ticket's `customer` is still `"Acme"`.

4. **Ticket listing pagination defaults and caps (FR12, locked decision).**
   *Given* 250 tickets exist in the DB,
   *when* a caller requests `GET /tickets` with no `page_size`,
   *then* exactly 30 tickets are returned; *and when* they request `page_size=150`, the response is `422`.

5. **Login does not distinguish bad username from bad password (FR1).**
   *Given* no account exists with username `ghost`, and account `agent1` exists with a different password than submitted,
   *when* each logs in with a wrong credential,
   *then* both requests return `401` with the same response body.

6. **Field validation rejects an out-of-range ticket on create (FR5).**
   *Given* a `POST /tickets` payload with `hours=41`,
   *when* the request is submitted,
   *then* the response is `422` and includes a field-level error naming `hours`, and no ticket is created.

7. **A password change logs the user out everywhere (FR23, FR26).**
   *Given* agent A holds a valid token,
   *when* A changes their password with the correct current password,
   *then* the response is `204`, any request with the old token returns `401`, and login works only with the new password.

8. **A reset request does not reveal whether an account exists (FR24).**
   *Given* `agent1@example.com` belongs to an active account and `nobody@example.com` belongs to none,
   *when* a reset is requested for each,
   *then* both return `202` with the same body, and exactly one email is sent, to `agent1@example.com`.

9. **A reset code works once (FR25).**
   *Given* a user has received a reset code,
   *when* they redeem it, and then the same code is submitted again,
   *then* the first request returns `204` and the second returns `400`, leaving the password set by the first.

10. **A ticket cannot skip a lifecycle step (FR8).**
   *Given* ticket 100 has `status=new` and an assigned agent,
   *when* that agent sends `PATCH /tickets/100` with `status=in_progress`,
   *then* the response is `409` and the ticket's status is still `new`.

11. **Only an assigned ticket can be opened (lifecycle).**
   *Given* ticket 100 has `status=new` and no assigned agent,
   *when* an admin sends `PATCH /tickets/100` with `status=open` and no `assigned_agent_id`,
   *then* the response is `409` and the ticket is unchanged.

12. **A rejected resolution needs a note and resumes work (FR27).**
   *Given* ticket 100 has `status=resolved`,
   *when* its agent sends `POST /tickets/100/resolution` with `decision=rejected` and no note,
   *then* the response is `422`, *and when* they resend it with a note, the response is `200`, the ticket's status is `in_progress`, and the note is stored.

13. **An `update`-mode import advances an existing ticket (FR14).**
   *Given* ticket `123456789` exists with `status=open`,
   *when* an admin imports a CSV in `update` mode with a row for `123456789` with `status=in_progress, customer="Other Co"`,
   *then* the response reports 1 updated and 0 skipped, and the ticket's status is `in_progress` and its customer is `"Other Co"`.

14. **The health check reports the database without exposing it (FR22).**
   *Given* no bearer token is sent,
   *when* a monitor calls `GET /health` while the database is up,
   *then* the response is `200` with `{"status": "ok"}`, *and when* the database is unreachable or does not answer within 2 seconds, the response is `503` with `{"status": "unavailable", "detail": "Database check failed"}` and contains no hostname, credentials, database name or driver message.

15. **Repeated logins are refused without revealing the account (FR28).**
   *Given* account `agent1` exists, `ghost` does not, and the per-username login limit is 10 in 15 minutes,
   *when* 11 failed logins are sent for each username, alternating between them within 15 minutes, each from a different IP,
   *then* the first 10 for each return `401`, the 11th for each returns `429` with the same body and a `Retry-After` of at most 900 seconds, neither response contains the username, and once the window ends a login for either returns `401` again.

16. **A refused reset request sends no email (FR28).**
   *Given* the per-email reset request limit is 5 an hour,
   *when* a reset is requested 6 times within an hour for `agent1@example.com` and 6 times for `nobody@example.com`,
   *then* the first 5 for each return `202`, the 6th for each returns `429` with the same body and `Retry-After`, and exactly 5 emails are sent, all to `agent1@example.com`.

17. **The import limit is per admin (FR28).**
   *Given* admins A and B and an import limit of 10 an hour,
   *when* A sends 11 imports within an hour and B then sends one,
   *then* A's 11th returns `429` with a `Retry-After` header, and B's import returns `200`.

18. **A stolen token cannot guess the current password without limit (FR23, FR28).**
   *Given* agent A is authenticated and the password change limit is 5 in 15 minutes,
   *when* A sends 5 password changes with a wrong current password and then a 6th with the correct one,
   *then* the first 5 return `400`, the 6th returns `429` with a `Retry-After` header and the password is unchanged, and another user's password change is not affected.

19. **An agent can see names but not addresses (FR29).**
   *Given* agent A is authenticated and agent B is deactivated,
   *when* A sends `GET /agents`,
   *then* the response is `200` and lists both with their id, username and active state, and contains no email address, *and when* A sends `GET /users`, the response is still `403`.

20. **Only a listed website can read an answer (FR30).**
   *Given* `CORS_ALLOWED_ORIGINS` is `https://portal.example.com`,
   *when* a browser page on that address calls the API,
   *then* the response names that address in `Access-Control-Allow-Origin`, *and when* a page on any other address does, the response carries no such header.

## 6. Non-goals (explicit)

- Frontend UI (API only).
- Hosting anywhere other than the two Render Blueprints (ADR 0005), which are `render.yaml` for the free setup on Neon and `render.production.yaml` for paid plans, and running more than one instance of either.
- Keeping the free setup's database off the public internet. Neon's free plan has no IP allow list, so it relies on the password and verified TLS, and the production Blueprint is the fix.
- Rate limits shared across several instances, and permanent account lockout. FR28 counts per process, which fits a single instance.
- Real-time notifications about tickets (websockets, push, email).
- Multi-tenancy (single organization/dataset).
- Ticket comments or full change-history/audit trail. Only current state is stored, except for resolution decisions, which are kept as a history (FR27).
- Soft delete: there is no delete endpoint for tickets or hard-delete for users at all in v1 — users are deactivated, never removed (FR19-21); tickets are permanent once created. Revisit only if a real need shows up.
- Refresh tokens / "remember me" (re-login on token expiry, FR4).
- Bulk CSV *export* (out of scope here — that's `csv_extractor`'s job; this project is the API/DB side).
- File attachments on tickets, full-text search beyond the listed filters, i18n/l10n.

## 7. Planned next (not yet specified)

These are agreed directions, and each needs its own requirements before implementation.

- **Time entries.** Agents log work on a ticket (hours, work date, optional note), and `hours` becomes the total of a ticket's entries.
- **Auto-close.** A `resolved` ticket with no decision after a set window (48 hours suggested) closes automatically. This needs a scheduled job, which the service does not have yet.
- **Customer access.** Customers record their own accept/reject decisions. This needs customer identities, a rule for which tickets each customer may see, and a separate authentication path.
- **SLA timers.** Response and resolution timers that pause while a ticket is `awaiting_customer`.

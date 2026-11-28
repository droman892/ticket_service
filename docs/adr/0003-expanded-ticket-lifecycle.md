# ADR 0003: Expanded ticket lifecycle and CSV import modes

**Status:** Accepted

## Context

The original lifecycle had three statuses (`open`, `in_progress`, `closed`) and allowed almost any move except leaving `closed`. A ticket could even be created as `closed`. That was too loose to describe how a support team actually works. It could not show that a ticket was waiting on the customer or on a third party, it did not record whether the customer agreed the issue was fixed, and nothing tied "someone is working on this" to an agent actually being assigned.

The CSV import had a related limit. A row for an existing ticket was always skipped, so an import could never move a ticket forward, even when the file came from a system that was the source of truth.

## Decision

- **Seven statuses.** A ticket goes `new -> open`, then through any mix of the three working statuses (`in_progress`, `awaiting_customer`, `on_hold`), then to `resolved`, and finally to `closed`. Every ticket starts as `new`. Moving backwards or skipping a step is refused with `409`.
- **The rules live in one pure module.** `services/ticket_lifecycle.py` holds the allowed moves as a table and does no database access. `PATCH`, the CSV import and the resolution endpoint all call it, so the three paths cannot drift apart, and the whole move matrix is tested without a database.
- **Resolution is a recorded decision, not a status edit.** A resolved ticket leaves that status only through `POST /tickets/{id}/resolution`. Accepting closes it. Rejecting sends it back to `in_progress` and requires a note, which the database also enforces with a CHECK constraint. Decisions go in their own `ticket_resolutions` table rather than a column, because a ticket can be rejected several times before it is accepted, and each attempt is worth keeping.
- **Status after `new` requires an agent.** `open` means an agent has claimed the ticket, so moving to `open` needs an `assigned_agent_id`, and a ticket past `new` cannot be unassigned. Assigning an agent never changes the status by itself, so status changes are always explicit.
- **Resending the current status is a no-op.** Without this, a client that resends a whole ticket to fix one field would be refused.
- **Two import modes.** `create` (the default) keeps the original behaviour and never touches an existing ticket. `update` overwrites an existing ticket's fields and status where the lifecycle allows it. The default stays safe, so an admin can only overwrite data by asking for it.

Three alternatives were rejected. An additive import mode (adding a row's `hours` to the stored total) was rejected because it is not idempotent, so uploading the same file twice would double the hours with nothing in the response to show it. Letting `PATCH` set `closed` directly was rejected because it would close tickets without recording the customer's decision. Linking status to assignment automatically (assigning moves a ticket to `open`) was rejected because a status change hidden inside a reassignment is easy to miss.

## Consequences

- The `status` enum is rebuilt by a migration, because Postgres can add enum values but cannot rename or remove them. Existing `open` and `in_progress` tickets without an agent become `new`, since they no longer meet the rule for those statuses. The downgrade is lossy and maps each new status to its nearest old one.
- Status values no longer match csv_extractor's three, so a CSV produced by that tool needs its `status` column mapped before import.
- A CSV row cannot accept or reject a resolution, because it has no column for the decision's note. Closing a resolved ticket always goes through the resolution endpoint.
- The "status after `new` requires an agent" rule is enforced in the application only. A database CHECK would fail on closed tickets imported unassigned under the old rules.
- Customers cannot yet record their own decisions, and resolved tickets do not close automatically. Both are planned (requirements.md, section 7) and need customer identities and a scheduled job respectively.

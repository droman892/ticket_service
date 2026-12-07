# ADR 0004: Serialize admin removals with an advisory lock

**Status:** Accepted

## Context

`PATCH /users/{id}` must never leave the system without an active admin because there is no signup and no other way to create one. The check "is another active admin left?" is a read followed by a write, so two admins who each demote the other at the same moment would both see one other admin and both succeed. The check needs a lock that makes the second removal wait and then count again.

The first version locked every active admin row (`SELECT ... FOR UPDATE`, in id order) and then the target row, for any change that touched `role` or `is_active`. That was correct but locked far too much. Deactivating an agent waited behind any transaction holding any admin row. Recording a ticket decision inserts a row that references the deciding user, and that foreign key check takes a key-share lock on the user, which conflicts with `FOR UPDATE`. So one admin's removal also blocked every ticket decision made by every other admin until it committed.

The router also loads the target before any lock, so the decision has to be made on a fresh read of the target, not on what the router saw.

## Decision

`_ensure_an_admin_remains` in `src/services/user_service.py` takes locks in this order and only as far as the change needs:

1. A change that can only add admins (a promotion, a reactivation or no role or activation change) returns at once and takes no lock.
2. Otherwise it re-reads the target under the row lock its own `UPDATE` will need, so that `UPDATE` never has to strengthen the lock later. Without an email change that is `FOR NO KEY UPDATE`, the mode an `UPDATE` of `role` or `is_active` takes anyway, and it does not conflict with the key-share lock of an insert that references the user. `email` has a unique index, which PostgreSQL treats as a key, so a request that also changes the email takes `FOR UPDATE` here instead. That mode waits for every open key-share holder, such as an uncommitted ticket decision by this user, and it has to wait here, before the advisory lock. With the weaker lock the wait would happen in the `UPDATE`, after the advisory lock was taken. Waiting for the row lock also means the decision is made on the latest committed version of the target.
3. If the target is not an active admin who would lose admin access, it returns. An agent edit holds exactly one row lock.
4. Otherwise it takes a transaction-scoped advisory lock with a fixed key (`lock_admin_removals` in `src/repositories/user_repository.py`) and then counts the other active admins. If none is left it refuses the change with `LastAdminError`.

**Why this cannot deadlock.** Without the advisory lock, every `update_user` holds at most one user row, so no two of them can each hold what the other wants. Whoever holds the advisory lock already holds its target row in the mode its `UPDATE` needs. After that it takes no further row locks and never waits on another removal. Its `UPDATE` can still wait on a unique index check, when another transaction has inserted or updated a row with the same email and not yet committed, such as a concurrent `POST /users`. That transaction never takes the advisory lock, so it never waits for the holder and finishes on its own. The holder therefore always finishes and releases both locks. The rule that keeps this true is that a holder of the advisory lock takes no further row locks and waits only on transactions that never take the advisory lock. The password hash for a request that also sets a password is computed before any lock, so a slow hash never holds up other removals.

**READ COMMITTED dependency.** The count after the advisory lock is a new statement, so under READ COMMITTED it gets a new snapshot and sees every removal that committed while this transaction waited. Under REPEATABLE READ or SERIALIZABLE the snapshot would date from before the wait, and two removals could both pass. The app uses PostgreSQL's default isolation level, and changing it would need this design revisited.

**One entry point.** Any future code path that changes a user's `role` or `is_active` must go through `_ensure_an_admin_remains`. A path that writes those columns directly would bypass both the check and the lock order.

Three alternatives were rejected.

- **Lock the target first, then all admin rows.** This avoids locking admins for agent edits, but two removals would each hold their own admin row and then wait for the other's, which deadlocks. Locking admins first avoids the deadlock only by bringing back the over-locking described above.
- **Optimistic re-check with retry.** Run the change without locks, re-count after the write and retry or roll back on a conflict. Under READ COMMITTED two concurrent removals cannot see each other's uncommitted writes, so both re-counts can still pass unless the transactions run SERIALIZABLE, which would need retry handling on every user update.
- **A sentinel row.** Lock one fixed row (for example in a settings table) instead of an advisory key. It works the same way but needs a new table and migration that hold no data, only a lock.

## Consequences

- Agent edits and ticket decisions no longer wait on admin removals. Admin removals run one at a time, which is fine for an operation this rare.
- Assigning a ticket takes `FOR SHARE` on the assigned agent's row, so a deactivation that is about to commit cannot be missed. That agent's own deactivation, role, email or password change waits for any assignment in flight, and a steady stream of overlapping assignments to one agent could delay it. Assignment transactions are short and never wait on the advisory lock, so this adds no lock cycle.
- The advisory key `0x746B745F61646D6E` ("tkt_admn" in ASCII) must not be reused by anything else on the same database.
- The design depends on READ COMMITTED and on the rule that the advisory lock holder takes no further row locks and waits only on transactions that never take the advisory lock. Both are stated in code comments next to the lock and covered by tests in `tests/concurrency/test_admin_removal_locks.py`.

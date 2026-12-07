# ADR 0002: Self-service password changes and emailed reset codes

**Status:** Accepted

## Context

The original spec listed self-service password reset as a non-goal. Only an admin could set a password, so a user who forgot theirs needed an admin, and an agent could not change a password they suspected was exposed. Users had no email address, and the API has no frontend.

Allowing self-service changes raised three questions. The first was how a user who has forgotten their password proves who they are. The second was what happens to tokens that are already issued, because access tokens are stateless JWTs that stay valid until they expire. The third was how a reset link works without a web page to open.

## Decision

- **Logged-in change.** `POST /auth/change-password` is open to any logged-in user and requires the current password, so a stolen token alone cannot take over an account.
- **Forgotten password.** Users gain a required, unique `email`. `POST /auth/password-reset/request` emails a single-use code that expires after 30 minutes, and `POST /auth/password-reset/confirm` redeems it. The request endpoint answers the same way whether or not the account exists, and the email is sent as a background task so SMTP latency cannot reveal the difference either.
- **The email carries a code, not a link.** With no frontend there is no page for a link to open, so the user submits the code to the confirm endpoint (for example from `/docs`).
- **Codes are stored as SHA-256 hashes.** A code is 256 bits of randomness, so a fast hash is safe here, unlike for passwords. A leaked database row cannot be redeemed.
- **Revocation through `token_version`.** Each user has an integer `token_version`, copied into every token as the `ver` claim. Every password change, whether made by the user, by an admin or with a reset code, goes through one function that increments it, and `get_current_user` rejects tokens whose version no longer matches.
- **Email transport.** Mail is sent with Python's standard `smtplib`, so there is no new Python dependency. Local development uses a Mailpit container that catches every message in a web inbox and delivers nothing.

Two alternatives were rejected. An admin-issued reset code needs no email setup, but the admin stays in the loop for every forgotten password. Accepting the 60-minute window for old tokens avoids a schema change, but it leaves a compromised token working after the password that issued it has been replaced.

## Consequences

- `users` gains `email` and `token_version`, and a new `password_reset_tokens` table stores code hashes. Rows created before the migration get a placeholder address on the reserved `.invalid` domain, which an admin must replace before that user can reset by email.
- Every `POST /users` must include an email.
- Changing a password logs the user out everywhere, including the session that made the change.
- A self-service change verifies the current password and hashes the new one before it takes any lock. It then re-reads the user row `FOR NO KEY UPDATE` and goes ahead only if the caller's token is still accepted against that row and the stored hash is the one it verified. A reset, an admin change or a deactivation that committed in between therefore wins and the request fails `401`, and one that arrives later waits for the commit and then applies on top. A wrong current password is also answered `401`, not `400`, when a re-read right after the password check finds the account changed, because the caller may have sent the password that is current now. This lock conflicts with the `FOR SHARE` lock that a ticket assignment takes on its agent. The self-service change holds only the user row and waits on nothing else, so no lock cycle can form, and whichever arrives second simply waits for the other to commit. (Added 2026-12-06.)
- A reset confirm also hashes before it locks anything. It then locks the user row, then every unused code for the account in id order, and checks again that the account is active and its own code is among them and unexpired. It does not compare the password or `token_version`, so a reset that confirms after an admin or self-service change replaces it, as a reset should. All unused codes are locked, not only its own, because a confirm marks the others used too. Two confirms of two unused codes that each locked their own code first would deadlock. A reset request locks the same codes in the same id order before it marks them used, so a request and a confirm cannot deadlock either. A request never takes a user row lock that conflicts with password changes, deactivations or assignments. Only real accounts would wait on one, so response times would reveal which addresses are registered, and an anonymous caller could stall ticket assignments to a chosen user. Its new code's foreign key check still takes `FOR KEY SHARE`, so it can wait briefly behind an admin email change, which is rare. (Added 2026-12-06.)
- A real deployment needs an SMTP provider and its credentials in the environment.
- Reset requests are not rate limited, so repeated requests can flood a user's inbox. Each new code cancels the previous one, which limits the damage to annoyance.
- A request for an existing account does slightly more database work than one for an unknown address. The difference is a few milliseconds, which is far smaller than the email send that was moved out of the request.

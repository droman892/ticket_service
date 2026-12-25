# ADR 0007: Allow named websites to call the API

**Status:** Accepted

## Context

A web portal will run in the browser on its own address. Browsers do not let a page read answers from a different address unless that server allows it (CORS). Until now this API allowed none, so only programs and pages on the same address could use it.

## Options considered

- **Allow every address (`*`).** Simple, and tokens are not sent automatically as cookies would be. Still, any website could then use a visitor's network to probe the API or try logins from many addresses, for no benefit here.
- **Serve the portal and the API from one address through a proxy.** Needs no CORS, but every request would then reach the API from the proxy, so the per-IP rate limits (ADR 0006) would count all users as one client unless the proxy's headers were trusted too.
- **Allow an exact list of addresses.** Keeps the client's own address, and keeps every other website out.

## Decision

`CORS_ALLOWED_ORIGINS` holds an exact list, empty by default. Startup fails on a wildcard, on an entry a browser would never send (a path or a trailing slash), and on `http` anywhere but the local machine. Only `GET`, `POST` and `PATCH` are allowed, only with the `Authorization` and `Content-Type` headers, and never with cookies. Pages may read `Retry-After` and `X-Request-ID`.

## Consequences

- Moving the portal to a new address means changing this setting.
- Preview copies of the portal on changing addresses cannot call the API.
- The framework sends a `500` from outside this check, so a page sees a server error as a failed connection. The request log still has it.

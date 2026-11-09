# ADR 0001: Use FastAPI as the web framework

**Status:** Accepted

## Context

ticket_service is an API-only backend with no frontend in scope. The requirements put most of their weight on correctness at the HTTP boundary. Every field has strict validation rules (a 9-digit `ticket_id`, fixed status and priority values), every protected endpoint needs a server-side role check, and bad input must fail with a clear status code rather than reach the database. The service talks to PostgreSQL through the async `asyncpg` driver. With no UI, the team also needs some way to explore and exercise the API by hand.

The realistic Python options were FastAPI, Flask and Django with Django REST Framework.

## Decision

Use FastAPI, served by Uvicorn.

- Request and response shapes are Pydantic models, so the same type hints validate input, serialize output and document the API.
- Dependency injection (`Depends`) expresses "must be logged in" and "must be an admin" once, in `src/api/deps.py`, and each endpoint declares which one it needs.
- It is async-native, which matches the async SQLAlchemy and `asyncpg` stack without mixing sync and async code.
- It generates an OpenAPI schema and an interactive `/docs` page from the code, which gives the team a usable client without building a UI.

Flask was rejected because validation, async support and API docs would each need a separate extension, which recreates what FastAPI provides by default. Django with DRF was rejected because its main advantages (its own ORM, admin site and server-rendered templates) are things this project either does not need or chose to handle differently, and it brings more framework than an API of this size requires.

## Consequences

- FastAPI includes less than Django, so the project picks and wires its own ORM (SQLAlchemy 2.0), migrations (Alembic) and token handling (PyJWT). Each is a separate dependency to keep current.
- There is no built-in admin site, so user management happens through the `/users` endpoints.
- FastAPI contains no server, so production needs an ASGI server (Uvicorn) and, in any real deployment, a TLS-terminating proxy or platform in front of it.
- Some FastAPI defaults conflict with the spec and must be overridden explicitly. For example, `HTTPBearer` returns 403 for a missing token, but the spec requires 401, so `deps.py` sets `auto_error=False` and raises 401 itself.

"""Which websites may call this API from a browser (ADR 0007)."""

from collections.abc import Sequence

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware


def allow_origins(app: FastAPI, origins: Sequence[str]) -> None:
    """Without an origin nothing is added, and browsers keep refusing every
    other site's calls."""
    if not origins:
        return
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(origins),
        allow_methods=["GET", "POST", "PATCH"],
        allow_headers=["Authorization", "Content-Type"],
        # Tokens travel in the Authorization header. No cookie is ever used,
        # so a browser never needs to attach one.
        allow_credentials=False,
        # A page may read only these two besides the few headers browsers
        # always allow: how long to wait after a 429, and the id that links
        # an error to the log.
        expose_headers=["Retry-After", "X-Request-ID"],
        max_age=600,
    )

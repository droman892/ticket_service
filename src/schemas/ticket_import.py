from typing import Literal

from pydantic import BaseModel

# create: rows for an existing ticket_id are skipped and the stored ticket
# is never touched. update: they overwrite it, if the lifecycle allows it.
ImportMode = Literal["create", "update"]


class ImportRowError(BaseModel):
    row_number: int
    ticket_id: str
    reason: str


class ImportResult(BaseModel):
    total: int
    inserted: int
    updated: int
    skipped: int
    errors: list[ImportRowError]

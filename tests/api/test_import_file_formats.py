"""CSV files as real spreadsheet tools save them, not as a test writes them.

Excel's "CSV UTF-8" option prepends a byte-order mark (BOM) and ends lines
with CRLF. A parser that only expects plain UTF-8 reads the BOM as part of
the first header name, so a perfectly valid file is rejected as having the
wrong columns. This is one of the most common CSV import bugs.
"""

from collections.abc import Awaitable, Callable

from httpx import AsyncClient

from src.models import Role, User

ROWS = "ticket_id,customer,priority,status,hours\r\n111111111,Acme,low,new,1.5\r\n"


async def _import(
    client: AsyncClient, headers: dict[str, str], content: bytes
) -> tuple[int, dict[str, object]]:
    response = await client.post(
        "/tickets/import", files={"file": ("tickets.csv", content, "text/csv")}, headers=headers
    )
    return response.status_code, response.json()


async def test_a_csv_saved_by_excel_with_a_byte_order_mark_imports(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    status_code, body = await _import(client, auth_headers(admin), b"\xef\xbb\xbf" + ROWS.encode("utf-8"))

    assert status_code == 200
    assert body["inserted"] == 1


async def test_a_row_with_an_extra_column_is_reported_not_silently_truncated(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    # An unquoted comma in a customer name ("Acme, Inc") shifts every later
    # field one column right. csv.DictReader keeps the overflow under a None
    # key, and the row would otherwise import with the wrong values.
    admin = await make_user(username="admin1", role=Role.ADMIN)
    content = b"ticket_id,customer,priority,status,hours\n111111111,Acme, Inc,low,new,1.5\n"

    status_code, body = await _import(client, auth_headers(admin), content)

    assert status_code == 200
    assert body["inserted"] == 0
    assert body["errors"] == [
        {"row_number": 2, "ticket_id": "111111111", "reason": "row has 6 values but the header has 5 columns"}
    ]


async def test_a_row_with_a_missing_column_is_reported_with_the_count(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    content = b"ticket_id,customer,priority,status,hours\n111111111,Acme,low,new\n"

    status_code, body = await _import(client, auth_headers(admin), content)

    assert status_code == 200
    assert body["errors"] == [
        {"row_number": 2, "ticket_id": "111111111", "reason": "row has 4 values but the header has 5 columns"}
    ]


async def test_a_file_containing_a_nul_byte_is_a_422_not_a_server_error(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    # PostgreSQL text columns cannot store NUL, so without a check the
    # INSERT fails and the import returns a 500.
    admin = await make_user(username="admin1", role=Role.ADMIN)
    content = b"ticket_id,customer,priority,status,hours\n111111111,Ac\x00me,low,new,1.5\n"

    status_code, body = await _import(client, auth_headers(admin), content)

    assert status_code == 422
    assert body["errors"][0] == {"field": "file", "location": "file", "message": "File contains a NUL byte"}

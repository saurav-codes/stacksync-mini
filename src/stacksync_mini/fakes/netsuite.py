"""A small local stand-in for the NetSuite REST API, contacts only.

What it copies from the Oracle docs:
  1. Reads go through SuiteQL, which is SQL sent by POST. It needs the header "Prefer: transient".
  2. Pages use limit and offset. The offset must be divisible by the limit.
  3. A bare date column prints as 9/21/2023, with no time. TO_CHAR prints the time too
     (the SuiteQL page lists TO_CHAR for numbers only, the saved search page shows it for dates).
  4. A normal write handles one record and answers 204 with no body. The id is in the Location header.
  5. A deleted row leaves the contact table. A separate table, deletedrecord, remembers it.
  6. Too many calls at the same moment give HTTP 429 CONCURRENCY_LIMIT_EXCEEDED. Retry later.

What it leaves out: login, batch writes (async jobs, 100 records each), POST and GET on a record, next page
links, the 100,000 row query cap, the unique contact name rule, and RCRD_HAS_BEEN_CHANGED errors.
All times here are UTC in whole seconds. The real deletedrecord table shows Pacific time. The docs do
not settle which time zone TO_CHAR(lastmodifieddate) prints, so check that on a real account.

Two query shapes work. The optional part goes on after the last contact we read.
D is TO_DATE('<time>', 'YYYY-MM-DD HH24:MI:SS'):
  SELECT <columns> FROM contact
    [WHERE lastmodifieddate > D OR (lastmodifieddate = D AND id > 5)] ORDER BY lastmodifieddate, id
  SELECT <columns> FROM deletedrecord WHERE scriptid = 'contact'
    [AND (deleteddate > D OR (deleteddate = D AND recordid > 5))] ORDER BY deleteddate, recordid
"""

import calendar
import random
import re
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from stacksync_mini.calls import Reply

HOST = "https://demo123.suitetalk.api.netsuite.com"
SUITEQL, CONTACT = "/services/rest/query/v1/suiteql", "/services/rest/record/v1/contact"
PAGE_MAX = 1000  # the documented default. Not settled by the docs: whether more is allowed.
WRITABLE = ["firstName", "lastName", "email", "phone", "externalId", "subsidiary"]  # SuiteQL uses lower case

D = r"TO_DATE\('[\d :-]+', 'YYYY-MM-DD HH24:MI:SS'\)"
COLUMNS = r"SELECT (?:[\w, ]|TO_CHAR\(\w+, 'YYYY-MM-DD HH24:MI:SS'\))+"
CHANGES = (
    rf"{COLUMNS} FROM contact(?: WHERE lastmodifieddate > {D} OR \(lastmodifieddate = {D} AND id > \d+\))?"
    r" ORDER BY lastmodifieddate, id"
)
DELETIONS = (
    rf"{COLUMNS} FROM deletedrecord WHERE scriptid = 'contact'(?: AND \(deleteddate > {D}"
    rf" OR \(deleteddate = {D} AND recordid > \d+\)\))? ORDER BY deleteddate, recordid"
)


def error(status: int, code: str, detail: str, **extra: Any) -> Reply:
    """Every NetSuite error has this shape. The useful code is inside o:errorDetails."""
    return (
        status,
        {},
        {
            "type": "https://www.w3.org/Protocols/rfc2616/rfc2616-sec10.html",
            "title": "Not Found" if status == 404 else "Bad Request",
            "status": status,
            **extra,
            "o:errorDetails": [{"detail": detail, "o:errorCode": code}],
        },
    )


class FakeNetSuite:
    def __init__(
        self, concurrency_error_rate: float = 0.0, seed: int = 1, clock: Callable[[], int] | None = None
    ) -> None:
        self.db = sqlite3.connect(":memory:")
        # AUTOINCREMENT: ids are numbers that only go up, and a deleted id is never used again.
        self.db.execute("""CREATE TABLE contact (id INTEGER PRIMARY KEY AUTOINCREMENT, firstname TEXT,
            lastname TEXT, email TEXT, phone TEXT, externalid TEXT UNIQUE, subsidiary TEXT,
            lastmodifieddate INTEGER)""")
        self.db.execute(
            "CREATE TABLE deletedrecord (recordid INTEGER, scriptid TEXT, name TEXT, deleteddate INTEGER)"
        )
        # Teach SQLite the two Oracle date functions. Then it can run the SuiteQL text as it is.
        self.db.create_function("TO_CHAR", 2, lambda t, _: time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t)))
        self.db.create_function(
            "TO_DATE", 2, lambda s, _: calendar.timegm(time.strptime(s, "%Y-%m-%d %H:%M:%S"))
        )
        self.concurrency_error_rate, self.rng = concurrency_error_rate, random.Random(seed)
        self.clock = clock or (lambda: int(time.time()))

    # ---------- the API: one method, shaped like HTTP ----------

    def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Reply:
        """Returns (status, headers, json)."""
        params, body, headers = params or {}, body or {}, headers or {}
        # The real limit counts calls running at once. This fake runs one at a time, so it rolls dice.
        if self.rng.random() < self.concurrency_error_rate:
            return error(
                429,
                "CONCURRENCY_LIMIT_EXCEEDED",
                "Concurrent request limit exceeded. Request blocked.",
                **{"o:errorCode": "USER_ERROR"},
            )
        if method == "POST" and path == SUITEQL:
            return self._suiteql(body["q"], params, headers)
        ref = re.fullmatch(CONTACT + r"/(?:eid:([\w-]+)|(\d+))", path)
        if not ref or method not in ("PUT", "PATCH", "DELETE") or (method == "PUT" and not ref[1]):
            return error(400, "INVALID_REQUEST", "The request could not be understood by the server.")
        column, key = ("externalid", ref[1]) if ref[1] else ("id", int(ref[2]))
        found = self.db.execute(f"SELECT id FROM contact WHERE {column} = ?", (key,)).fetchone()
        if method == "PUT":  # upsert: create or update. The answer does not say which one happened.
            return self._save(found and found[0], {**body, "externalId": key})
        if not found:
            return error(404, "NONEXISTENT_ID", "Record does not exist.")
        if method == "PATCH":
            return self._save(found[0], body)
        self.admin_user_delete(found[0])
        return 204, {}, None

    def _suiteql(self, q: str, params: dict[str, Any], headers: dict[str, str]) -> Reply:
        # Not settled by the docs: the error codes for a missing header, a bad page or a bad query.
        if headers.get("Prefer") != "transient":
            return error(400, "INVALID_REQUEST", "The header Prefer: transient is required.")
        limit, offset = int(params.get("limit", PAGE_MAX)), int(params.get("offset", 0))
        if not 1 <= limit <= PAGE_MAX or offset < 0 or offset % limit:
            return error(
                400, "INVALID_REQUEST", "Limit must be 1 to 1000, and offset must be divisible by limit."
            )
        if not re.fullmatch(f"{CHANGES}|{DELETIONS}", q):
            return error(
                400, "INVALID_REQUEST", "fake_netsuite only understands the two queries in its docstring."
            )
        try:
            result = self.db.execute(q)
            names, rows = [c[0].lower() for c in result.description], result.fetchall()
        except sqlite3.OperationalError as e:  # an unknown column or an impossible date
            return error(400, "INVALID_REQUEST", f"Invalid query: {e}")
        # Each page runs the query again, so a row that changes between two pages can be missed.
        # Not settled by the docs: whether the real pages move like this too.
        items: list[dict[str, Any]] = [
            {"links": [], **{n: self._print(n, v) for n, v in zip(names, row, strict=True)}}
            for row in rows[offset : offset + limit]
        ]
        return (
            200,
            {},
            {
                "links": [],
                "count": len(items),
                "hasMore": offset + limit < len(rows),
                "items": items,
                "offset": offset,
                "totalResults": len(rows),
            },
        )

    def _print(self, name: str, value: Any) -> str | None:
        if name in ("lastmodifieddate", "deleteddate") and isinstance(value, int):
            return "{1}/{2}/{0}".format(*time.gmtime(value))  # month/day/year, as in the docs example
        # Ids come back as text. Compare them as numbers, because "10" sorts before "9" as text.
        # Not settled by the docs: one page shows numbers as text, another does not. Empty columns: null here.
        return None if value is None else str(value)

    def _save(self, record_id: int | str | None, body: dict[str, Any]) -> Reply:
        """Create when record_id is None, else update. Fields left out stay the same, null clears one."""
        # A wrong field name is ignored: the real API only warns in a header by default.
        new = {k.lower(): body[k] for k in WRITABLE if k in body}
        if new.get("subsidiary"):
            # A link to another record is sent as {"id": "1"}.
            new["subsidiary"] = str(new["subsidiary"]["id"])
        needed = ("firstname", "lastname", "subsidiary")
        old = self.db.execute(
            f"SELECT {', '.join(needed)} FROM contact WHERE id = ?", (record_id,)
        ).fetchone()
        first, last, subsidiary = (
            new.get(k, v) for k, v in zip(needed, old or (None, None, None), strict=True)
        )
        # entityId (the full name) and subsidiary are required. NetSuite builds entityId from the names.
        # Not settled by the docs: the REST code for these errors. INVALID_CONTENT is for a bad value.
        if not (first or last) or not subsidiary:
            field = "subsidiary" if first or last else "entityId"
            return error(400, "INVALID_CONTENT", f"Missing required value for mandatory field: {field}")
        if new.get("email") and "@" not in new["email"]:
            return error(400, "INVALID_CONTENT", "Email address is not valid.")
        new["lastmodifieddate"] = self.clock()  # moves even when no value changed. Not settled by the docs.
        try:
            if record_id:
                self.db.execute(
                    f"UPDATE contact SET {', '.join(f'{k} = ?' for k in new)} WHERE id = ?",
                    [*new.values(), record_id],
                )
            else:
                marks = ", ".join("?" * len(new))
                record_id = self.db.execute(
                    f"INSERT INTO contact ({', '.join(new)}) VALUES ({marks})", list(new.values())
                ).lastrowid
        except sqlite3.IntegrityError:
            # Another contact has this external id. Not settled by the docs: the code.
            return error(400, "DUP_RCRD", "This record already exists")
        # The docs show Location for create and PATCH. For PUT it is not settled, so we assume the same.
        return 204, {"Location": f"{HOST}{CONTACT}/{record_id}"}, None

    # ---------- not API: things people do inside NetSuite ----------

    def admin_seed(self, n: int, first_external_id: int = 1) -> None:
        """Load n contacts in one go, like a CSV import. They all share one timestamp."""
        for k in range(first_external_id, first_external_id + n):
            self._save(
                None,
                {
                    "firstName": "User",
                    "lastName": str(k),
                    "email": f"user{k}@example.com",
                    "phone": f"555-{k:04d}",
                    "externalId": f"app-{k}",
                    "subsidiary": {"id": "1"},
                },
            )

    def admin_user_edit(self, record_id: int | str | None, **values: Any) -> Reply:
        """Someone edits a contact in the NetSuite screen. Field names are the REST ones, like firstName."""
        return self._save(record_id, values)

    def admin_user_delete(self, record_id: int | str) -> None:
        """The row goes away for good. deletedrecord keeps the id, but not our external id."""
        self.db.execute(
            "INSERT INTO deletedrecord SELECT id, 'contact', trim(coalesce(firstname, '') || ' ' ||"
            " coalesce(lastname, '')), ? FROM contact WHERE id = ?",
            (self.clock(), record_id),
        )
        self.db.execute("DELETE FROM contact WHERE id = ?", (record_id,))

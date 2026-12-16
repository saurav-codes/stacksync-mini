"""A small local stand-in for the Salesforce REST API.

Step 1 of stacksync-mini. It stores Contacts in SQLite and answers calls shaped
like the real REST API, including the behaviour that makes syncing hard:

  1. 18-character record Ids ("003..." means Contact).
  2. Paged query results: big results come back in pages, with nextRecordsUrl.
  3. Timestamps in whole seconds, so many rows can share one SystemModstamp.
  4. A daily API request allowance: HTTP 403 REQUEST_LIMIT_EXCEEDED when used up.
  5. Bulk writes (sObject Collections) of at most 200 records per call, where
     some records can fail while the rest succeed (allOrNone = false).
  6. Random UNABLE_TO_LOCK_ROW errors that usually succeed on retry.
  7. Read-only fields: Name is computed from FirstName + LastName, so writing it fails.
  8. Deletes go to a recycle bin: /query hides them, /queryAll shows IsDeleted = true.
  9. Automation can change SystemModstamp without changing LastModifiedDate.

Only one query shape is understood (it is the one a sync needs):
  SELECT <fields> FROM Contact [WHERE SystemModstamp >= <datetime>] ORDER BY SystemModstamp, Id
and its bookmark form, which continues after one exact record:
  ... WHERE SystemModstamp > <t> OR (SystemModstamp = <t> AND Id > '<id>') ORDER BY SystemModstamp, Id
"""

import calendar
import itertools
import random
import re
import sqlite3
import time
from collections.abc import Callable, Iterable
from typing import Any

from stacksync_mini.calls import Reply

API = "/services/data/v62.0"
MAX_COLLECTION = 200  # Salesforce: a collection call takes at most 200 records
PAGE_DEFAULT, PAGE_MIN, PAGE_MAX = 2000, 200, 2000  # query page size rules
WRITABLE = {"FirstName", "LastName", "Email", "Phone", "External_Id__c"}
FIELDS = [
    "Id",
    "FirstName",
    "LastName",
    "Name",
    "Email",
    "Phone",
    "External_Id__c",
    "IsDeleted",
    "CreatedDate",
    "LastModifiedDate",
    "SystemModstamp",
]
type Record = dict[str, Any]

BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def make_id(n: int) -> str:
    """15 case-sensitive characters, then 3 checksum characters.
    The checksum lets case-insensitive tools (Excel, some databases) tell Ids apart."""
    body = ""
    while n:
        n, r = divmod(n, 62)
        body = BASE62[r] + body
    id15 = "003" + "Dn0" + body.rjust(9, "0")  # 003 = Contact, Dn0 = made-up instance
    suffix = ""
    for chunk in range(3):
        bits = sum(1 << i for i, c in enumerate(id15[chunk * 5 : chunk * 5 + 5]) if c.isupper())
        suffix += "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"[bits]
    return id15 + suffix


def to_api_time(seconds: float) -> str:
    """Salesforce prints datetimes like 2026-12-16T10:00:00.000+0000 (whole seconds)."""
    return time.strftime("%Y-%m-%dT%H:%M:%S.000+0000", time.gmtime(seconds))


def from_soql_time(text: str) -> int:
    return calendar.timegm(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S"))


def error(code: str, message: str, fields: Iterable[str] = ()) -> dict[str, Any]:
    return {"success": False, "errors": [{"statusCode": code, "message": message, "fields": list(fields)}]}


class FakeSalesforce:
    def __init__(
        self,
        daily_limit: int = 15000,
        lock_error_rate: float = 0.0,
        seed: int = 1,
        clock: Callable[[], int] | None = None,
    ) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.execute("""CREATE TABLE contact (
            Id TEXT PRIMARY KEY, FirstName TEXT, LastName TEXT, Email TEXT, Phone TEXT,
            External_Id__c TEXT UNIQUE, IsDeleted INTEGER DEFAULT 0,
            CreatedDate INTEGER, LastModifiedDate INTEGER, SystemModstamp INTEGER)""")
        self.ids = itertools.count(1)
        self.daily_limit, self.used = daily_limit, 0
        self.lock_error_rate, self.rng = lock_error_rate, random.Random(seed)
        self.clock = clock or (lambda: int(time.time()))
        # For nextRecordsUrl: query locator -> the full result list and the page size.
        self.saved_queries: dict[str, tuple[list[Record], int]] = {}

    # ---------- the API: one method, shaped like HTTP ----------

    def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Reply:
        """Returns (status, headers, json). Every call uses one request from the daily allowance."""
        if self.used >= self.daily_limit:
            return (
                403,
                self._limit_header(),
                [{"errorCode": "REQUEST_LIMIT_EXCEEDED", "message": "TotalRequests Limit exceeded."}],
            )
        self.used += 1
        params, body, headers = params or {}, body or {}, headers or {}
        status: int
        data: Any
        route = path[len(API) :] if path.startswith(API) else path

        if method == "GET" and route in ("/query", "/queryAll"):
            status, data = self._query(params["q"], route == "/queryAll", headers)
        elif method == "GET" and route.startswith(("/query/", "/queryAll/")):
            status, data = self._next_page(route.split("/")[-1])
        elif method == "POST" and route == "/composite/sobjects":
            status, data = self._write_many(body["records"], body.get("allOrNone", False), "create")
        elif method == "PATCH" and route == "/composite/sobjects":
            status, data = self._write_many(body["records"], body.get("allOrNone", False), "update")
        elif method == "PATCH" and route == "/composite/sobjects/Contact/External_Id__c":
            status, data = self._write_many(body["records"], body.get("allOrNone", False), "upsert")
        elif method == "DELETE" and route == "/composite/sobjects":
            status, data = self._delete_many(params["ids"].split(","), params.get("allOrNone") == "true")
        elif method == "GET" and route == "/limits":
            status, data = (
                200,
                {"DailyApiRequests": {"Max": self.daily_limit, "Remaining": self.daily_limit - self.used}},
            )
        else:
            status, data = (
                404,
                [{"errorCode": "NOT_FOUND", "message": "The requested resource does not exist"}],
            )
        return status, self._limit_header(), data

    def _limit_header(self) -> dict[str, str]:
        # The real API sends this on every response so clients can slow down early.
        return {"Sforce-Limit-Info": f"api-usage={self.used}/{self.daily_limit}"}

    # ---------- reads ----------

    def _query(self, soql: str, include_deleted: bool, headers: dict[str, str]) -> tuple[int, Any]:
        # The optional OR (...) part is the sync's bookmark: "everything after this timestamp and Id".
        m = re.fullmatch(
            r"SELECT (.+) FROM Contact(?: WHERE SystemModstamp (>=|>) (\S+)"
            r"(?: OR \(SystemModstamp = (\S+) AND Id > '(\w+)'\))?)?"
            r" ORDER BY SystemModstamp, Id",
            soql.strip(),
        )
        if not m:
            return 400, [
                {
                    "errorCode": "MALFORMED_QUERY",
                    "message": "fake_salesforce only understands: "
                    "SELECT ... FROM Contact [WHERE SystemModstamp >= ..."
                    " [OR (SystemModstamp = ... AND Id > '...')]]"
                    " ORDER BY SystemModstamp, Id",
                }
            ]
        fields = [f.strip() for f in m.group(1).split(",")]
        unknown = [f for f in fields if f not in FIELDS]
        if unknown:
            return 400, [
                {
                    "errorCode": "INVALID_FIELD",
                    "message": f"No such column '{unknown[0]}' on entity 'Contact'",
                }
            ]
        where: list[str] = []
        args: list[int | str] = []
        if not include_deleted:
            where.append("IsDeleted = 0")  # /query hides deleted rows, /queryAll does not
        if m.group(4):
            where.append(f"(SystemModstamp {m.group(2)} ? OR (SystemModstamp = ? AND Id > ?))")
            args += [from_soql_time(m.group(3)), from_soql_time(m.group(4)), m.group(5)]
        elif m.group(2):
            where.append(f"SystemModstamp {m.group(2)} ?")
            args.append(from_soql_time(m.group(3)))
        sql = "SELECT * FROM contact" + (" WHERE " + " AND ".join(where) if where else "")
        rows = self.db.execute(sql + " ORDER BY SystemModstamp, Id", args).fetchall()
        records = [self._record(row, fields) for row in rows]

        # Page size: the client may ask for 200..2000 with this header; the API may still send fewer.
        size = PAGE_DEFAULT
        asked = re.search(r"batchSize=(\d+)", headers.get("Sforce-Query-Options", ""))
        if asked:
            size = min(max(int(asked.group(1)), PAGE_MIN), PAGE_MAX)
        locator = f"01gDn{len(self.saved_queries):010d}"
        self.saved_queries[locator] = (records, size)
        return 200, self._page(locator, 0)

    def _next_page(self, locator_and_offset: str) -> tuple[int, Any]:
        locator, offset = locator_and_offset.rsplit("-", 1)
        if locator not in self.saved_queries:
            return 400, [{"errorCode": "INVALID_QUERY_LOCATOR", "message": "invalid query locator"}]
        return 200, self._page(locator, int(offset))

    def _page(self, locator: str, offset: int) -> dict[str, Any]:
        # This mock freezes the result list when the query runs and hands it out page by page.
        records, size = self.saved_queries[locator]
        page = {
            "totalSize": len(records),
            "done": offset + size >= len(records),
            "records": records[offset : offset + size],
        }
        if not page["done"]:
            page["nextRecordsUrl"] = f"{API}/query/{locator}-{offset + size}"
        return page

    def _record(self, row: tuple[Any, ...], fields: list[str]) -> dict[str, Any]:
        r = dict(
            zip(
                [
                    "Id",
                    "FirstName",
                    "LastName",
                    "Email",
                    "Phone",
                    "External_Id__c",
                    "IsDeleted",
                    "CreatedDate",
                    "LastModifiedDate",
                    "SystemModstamp",
                ],
                row,
                strict=True,
            )
        )
        r["Name"] = " ".join(x for x in (r["FirstName"], r["LastName"]) if x)  # computed, never stored
        r["IsDeleted"] = bool(r["IsDeleted"])
        for t in ("CreatedDate", "LastModifiedDate", "SystemModstamp"):
            r[t] = to_api_time(r[t])
        out: dict[str, Any] = {"attributes": {"type": "Contact", "url": f"{API}/sobjects/Contact/{r['Id']}"}}
        out.update({f: r[f] for f in fields})
        return out

    # ---------- writes ----------

    def _write_many(self, records: list[Record], all_or_none: bool, mode: str) -> tuple[int, Any]:
        if len(records) > MAX_COLLECTION:
            return 400, [
                {
                    "errorCode": "EXCEEDED_ID_LIMIT",
                    "message": "record limit reached. cannot submit more than 200 records into this call",
                }
            ]
        results = [self._write_one(rec, mode) for rec in records]
        return 200, self._finish(results, all_or_none, keep_id=(mode == "update"))

    def _finish(self, results: list[Record], all_or_none: bool, keep_id: bool) -> list[Record]:
        """allOrNone = false: keep what worked. allOrNone = true: one failure undoes the whole call.
        A rolled-back update still reports its Id. A rolled-back create has none: the record never existed."""
        if all_or_none and not all(r["success"] for r in results):
            self.db.rollback()
            return [
                r
                if not r["success"]
                else {
                    **({"id": r["id"]} if keep_id else {}),
                    **error(
                        "ALL_OR_NONE_OPERATION_ROLLED_BACK",
                        "Record rolled back because not all records were valid and the request was using"
                        " AllOrNone header",
                    ),
                }
                for r in results
            ]
        self.db.commit()
        return results

    def _write_one(self, rec: dict[str, Any], mode: str) -> dict[str, Any]:
        # Salesforce trims spaces at both ends of a text value before saving it.
        values = {
            k: v.strip() if isinstance(v, str) else v for k, v in rec.items() if k not in ("attributes", "Id")
        }
        read_only = [k for k in values if k not in WRITABLE]
        if read_only:
            return error(
                "INVALID_FIELD_FOR_INSERT_UPDATE",
                f"Unable to create/update fields: {', '.join(read_only)}.",
                read_only,
            )
        if "Email" in values and values["Email"] and "@" not in values["Email"]:
            return error(
                "INVALID_EMAIL_ADDRESS", f"Email: invalid email address: {values['Email']}", ["Email"]
            )

        existing = None
        if mode == "update":
            existing = self.db.execute(
                "SELECT Id, IsDeleted FROM contact WHERE Id = ?", (rec.get("Id"),)
            ).fetchone()
            if not existing:
                return error("INVALID_CROSS_REFERENCE_KEY", "invalid cross reference id", ["Id"])
            if existing[1]:
                return error("ENTITY_IS_DELETED", "entity is deleted", [])
        elif mode == "upsert":
            existing = self.db.execute(
                "SELECT Id, IsDeleted FROM contact WHERE External_Id__c = ? AND IsDeleted = 0",
                (values.get("External_Id__c"),),
            ).fetchone()

        # A new contact needs a LastName. An existing one may leave it out, but can't blank it.
        if not values.get("LastName", existing):
            return error("REQUIRED_FIELD_MISSING", "Required fields are missing: [LastName]", ["LastName"])

        now = self.clock()
        if existing:
            # Another user or process may hold the row: the real API says UNABLE_TO_LOCK_ROW.
            if self.rng.random() < self.lock_error_rate:
                return error("UNABLE_TO_LOCK_ROW", "unable to obtain exclusive access to this record", [])
            if values:
                sets = ", ".join(f"{k} = ?" for k in values)
                try:
                    self.db.execute(
                        f"UPDATE contact SET {sets}, LastModifiedDate = ?, SystemModstamp = ? WHERE Id = ?",
                        [*values.values(), now, now, existing[0]],
                    )
                except sqlite3.IntegrityError:
                    return self._duplicate(values["External_Id__c"])
            return {
                "id": existing[0],
                "success": True,
                "errors": [],
                **({"created": False} if mode == "upsert" else {}),
            }

        new_id = make_id(next(self.ids))
        try:
            self.db.execute(
                "INSERT INTO contact (Id, FirstName, LastName, Email, Phone, External_Id__c,"
                " CreatedDate, LastModifiedDate, SystemModstamp) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    new_id,
                    values.get("FirstName"),
                    values["LastName"],
                    values.get("Email"),
                    values.get("Phone"),
                    values.get("External_Id__c"),
                    now,
                    now,
                    now,
                ),
            )
        except sqlite3.IntegrityError:
            return self._duplicate(values["External_Id__c"])
        return {
            "id": new_id,
            "success": True,
            "errors": [],
            **({"created": True} if mode == "upsert" else {}),
        }

    def _duplicate(self, external_id: str) -> dict[str, Any]:
        holder = self.db.execute(
            "SELECT Id FROM contact WHERE External_Id__c = ?", (external_id,)
        ).fetchone()[0]
        return error(
            "DUPLICATE_VALUE",
            f"duplicate value found: External_Id__c duplicates value on record with id: {holder}",
            ["External_Id__c"],
        )

    def _delete_many(self, ids: list[str], all_or_none: bool) -> tuple[int, Any]:
        if len(ids) > MAX_COLLECTION:
            return 400, [
                {
                    "errorCode": "EXCEEDED_ID_LIMIT",
                    "message": "record limit reached. cannot submit more than 200 records into this call",
                }
            ]
        now = self.clock()
        results: list[Record] = []
        for i in ids:
            found = self.db.execute("SELECT IsDeleted FROM contact WHERE Id = ?", (i,)).fetchone()
            if not found:
                results.append(error("INVALID_CROSS_REFERENCE_KEY", "invalid cross reference id", []))
                continue
            if found[0]:
                results.append(error("ENTITY_IS_DELETED", "entity is deleted", []))
                continue
            # Soft delete: the row goes to the recycle bin and gets a new SystemModstamp.
            self.db.execute("UPDATE contact SET IsDeleted = 1, SystemModstamp = ? WHERE Id = ?", (now, i))
            results.append({"id": i, "success": True, "errors": []})
        return 200, self._finish(results, all_or_none, keep_id=True)

    # ---------- not API: things people and automation do inside Salesforce ----------

    def admin_seed(self, n: int, first_external_id: int = 1) -> None:
        """Bulk-load n contacts in one go, like a data import. They all share one timestamp."""
        now = self.clock()
        for i in range(n):
            k = first_external_id + i
            self.db.execute(
                "INSERT INTO contact (Id, FirstName, LastName, Email, Phone, External_Id__c,"
                " CreatedDate, LastModifiedDate, SystemModstamp) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    make_id(next(self.ids)),
                    "User",
                    str(k),
                    f"user{k}@example.com",
                    f"555-{k:04d}",
                    f"app-{k}",
                    now,
                    now,
                    now,
                ),
            )
        self.db.commit()

    def admin_user_edit(self, record_id: str, **values: str | None) -> None:
        """A sales rep edits a record in the Salesforce UI. Uses no API calls."""
        now = self.clock()
        sets = ", ".join(f"{k} = ?" for k in values)
        self.db.execute(
            f"UPDATE contact SET {sets}, LastModifiedDate = ?, SystemModstamp = ? WHERE Id = ?",
            [*values.values(), now, now, record_id],
        )
        self.db.commit()

    def admin_automation_touch(self, record_id: str) -> None:
        """A background process changes the row: SystemModstamp moves, LastModifiedDate does not.
        This is why a sync polls SystemModstamp."""
        self.db.execute("UPDATE contact SET SystemModstamp = ? WHERE Id = ?", (self.clock(), record_id))
        self.db.commit()

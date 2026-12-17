"""Everything the sync knows about NetSuite.

What is different from Salesforce:
  - deleted contacts move to another list, so we read two lists
  - one write call takes one contact
  - the limit is how many calls run at the same time, not how many we make in a day
"""

import time
from collections.abc import Callable, Iterator
from typing import Any

from stacksync_mini.calls import Caller, Reply
from stacksync_mini.contact import Answer, AppContact, Change, Kind, LastRead, Refused, Saved
from stacksync_mini.fakes.netsuite import CONTACT, SUITEQL, FakeNetSuite

# Our field -> NetSuite's field. When we read, NetSuite writes it in lower case.
NAMES = {"first_name": "firstName", "last_name": "lastName", "email": "email", "phone": "phone"}
TIME = "'YYYY-MM-DD HH24:MI:SS'"  # without this, NetSuite gives the day but not the time
SUBSIDIARY = {"id": "1"}  # the company inside NetSuite that new contacts belong to


class NetSuiteConnector:
    name = "netsuite"
    batch = 1
    lists: tuple[str, ...] = ("contacts", "deleted")

    def __init__(
        self, app: FakeNetSuite, clock: Callable[[], int], page_size: int = 1000, **options: Any
    ) -> None:
        self.clock = clock
        self.page_size = page_size
        self.caller = Caller(app.request, **options)

    # ---------- read ----------

    def changes_after(self, list_name: str, last_read: LastRead | None) -> Iterator[list[AppContact]]:
        # Contacts from the current second wait for the next pull, as in Salesforce.
        this_second = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(self.clock()))
        while True:
            page = self._ask(self._query(list_name, last_read))
            ready = [record for record in page["items"] if record["changed"] < this_second]
            yield [self._to_contact(record, deleted=list_name == "deleted") for record in ready]
            if not page["hasMore"] or len(ready) < len(page["items"]):
                return
            # Go on from the last contact we read. Page numbers shift when contacts change.
            last_read = ready[-1]["changed"], ready[-1]["id"]

    def _ask(self, query: str) -> Any:
        status, _, body = self.caller.call(
            "POST",
            SUITEQL,
            params={"limit": self.page_size},
            body={"q": query},
            headers={"Prefer": "transient"},
        )
        if status != 200:
            raise RuntimeError(body)
        return body

    def _query(self, list_name: str, last_read: LastRead | None) -> str:
        if list_name == "deleted":
            after = f" AND ({self._after('deleteddate', 'recordid', last_read)})" if last_read else ""
            return (
                f"SELECT recordid AS id, TO_CHAR(deleteddate, {TIME}) AS changed FROM deletedrecord"
                f" WHERE scriptid = 'contact'{after} ORDER BY deleteddate, recordid"
            )
        after = f" WHERE {self._after('lastmodifieddate', 'id', last_read)}" if last_read else ""
        return (
            f"SELECT id, firstname, lastname, email, phone, externalid, TO_CHAR(lastmodifieddate, {TIME})"
            f" AS changed FROM contact{after} ORDER BY lastmodifieddate, id"
        )

    def _after(self, date_column: str, id_column: str, last_read: LastRead) -> str:
        date = f"TO_DATE('{last_read[0]}', {TIME})"
        return f"{date_column} > {date} OR ({date_column} = {date} AND {id_column} > {last_read[1]})"

    def _to_contact(self, record: dict[str, Any], deleted: bool) -> AppContact:
        return AppContact(
            app_id=record["id"],
            values=[record.get(name.lower()) for name in NAMES.values()],
            last_read=(record["changed"], record["id"]),
            deleted=deleted,
            create_key=record.get("externalid"),
        )

    # ---------- write ----------

    def write(self, kind: Kind, changes: list[Change]) -> list[Answer]:
        return [self._write_one(kind, change) for change in changes]

    def _write_one(self, kind: Kind, change: Change) -> Answer:
        if kind == "deleted":
            reply = self.caller.call("DELETE", f"{CONTACT}/{change.app_id}")
            return Saved() if reply[0] == 404 else self._to_answer(reply)  # 404: already gone
        record: dict[str, Any] = {NAMES[field]: value for field, value in change.to_write.items()}
        if kind == "updated":
            return self._to_answer(self.caller.call("PATCH", f"{CONTACT}/{change.app_id}", body=record))
        # PUT with "eid:" is "create or update" by our key, so sending this twice still makes one contact.
        record["subsidiary"] = SUBSIDIARY
        return self._to_answer(self.caller.call("PUT", f"{CONTACT}/eid:{change.create_key}", body=record))

    def _to_answer(self, reply: Reply) -> Answer:
        status, headers, body = reply
        if status == 204:  # it worked. The id is the last part of a link
            return Saved(headers["Location"].split("/")[-1] if "Location" in headers else None)
        if status in (400, 404):
            error = body["o:errorDetails"][0]
            return Refused(error["o:errorCode"], error["detail"])
        raise RuntimeError(body)

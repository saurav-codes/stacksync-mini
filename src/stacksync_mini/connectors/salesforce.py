"""Everything the sync knows about Salesforce."""

from collections.abc import Callable, Iterator
from typing import Any

from stacksync_mini.calls import Caller, TryLater
from stacksync_mini.contact import Answer, AppContact, Busy, Change, Kind, LastRead, Refused, Saved
from stacksync_mini.fakes.salesforce import API, FakeSalesforce, to_api_time

# Our field -> Salesforce's field.
NAMES = {"first_name": "FirstName", "last_name": "LastName", "email": "Email", "phone": "Phone"}
WRITE_URL = f"{API}/composite/sobjects"
ALREADY_GONE = ("ENTITY_IS_DELETED", "INVALID_CROSS_REFERENCE_KEY")  # in the recycle bin, or gone for good
OUR_SHARE = 0.9  # stop at 90% of the daily calls. The customer's other tools need some too
REST_SECONDS = 3600


class SalesforceConnector:
    name = "salesforce"
    batch = 200  # the most that Salesforce takes in one call
    lists: tuple[str, ...] = ("contacts",)  # deleted contacts are in the same list, with a flag

    def __init__(
        self, app: FakeSalesforce, clock: Callable[[], int], page_size: int = 2000, **options: Any
    ) -> None:
        self.clock = clock
        self.page_size = page_size
        self.caller = Caller(app.request, **options)
        self.rest_until = 0

    # ---------- read ----------

    def changes_after(self, list_name: str, last_read: LastRead | None) -> Iterator[list[AppContact]]:
        # More contacts can still get the current second, some with a smaller id than the last one we read.
        # We would skip those, so contacts from this second wait for the next pull.
        this_second = to_api_time(self.clock())
        # queryAll, not query: only queryAll shows deleted contacts.
        page = self._call(
            "GET",
            f"{API}/queryAll",
            params={"q": self._query(last_read)},
            headers={"Sforce-Query-Options": f"batchSize={self.page_size}"},
        )
        while True:
            ready = [record for record in page["records"] if record["SystemModstamp"] < this_second]
            yield [self._to_contact(record) for record in ready]
            if page["done"] or len(ready) < len(page["records"]):
                return
            page = self._call("GET", page["nextRecordsUrl"])

    def _query(self, last_read: LastRead | None) -> str:
        fields = ", ".join(NAMES.values())
        where = ""
        if last_read:
            # The time alone is not enough: thousands of contacts can share one second.
            time, last_id = last_read[0][:19] + "Z", last_read[1]
            where = f" WHERE SystemModstamp > {time} OR (SystemModstamp = {time} AND Id > '{last_id}')"
        return (
            f"SELECT Id, {fields}, External_Id__c, IsDeleted, SystemModstamp FROM Contact{where}"
            " ORDER BY SystemModstamp, Id"
        )

    def _to_contact(self, record: dict[str, Any]) -> AppContact:
        return AppContact(
            app_id=record["Id"],
            values=[record[name] for name in NAMES.values()],
            last_read=(record["SystemModstamp"], record["Id"]),
            deleted=record["IsDeleted"],
            create_key=record["External_Id__c"],
        )

    # ---------- write ----------

    def write(self, kind: Kind, changes: list[Change]) -> list[Answer]:
        if kind == "deleted":
            ids = ",".join(str(change.app_id) for change in changes)
            results = self._call("DELETE", WRITE_URL, params={"ids": ids})
        elif kind == "updated":
            records = [{"Id": change.app_id, **self._to_record(change)} for change in changes]
            results = self._call("PATCH", WRITE_URL, body={"records": records})
        else:
            # "Create or update" by our key, so sending this twice still makes one contact.
            records = [{"External_Id__c": change.create_key, **self._to_record(change)} for change in changes]
            results = self._call("PATCH", f"{WRITE_URL}/Contact/External_Id__c", body={"records": records})
        return [self._to_answer(kind, result) for result in results]

    def _to_record(self, change: Change) -> dict[str, Any]:
        values = {NAMES[field]: value for field, value in change.to_write.items()}
        return {"attributes": {"type": "Contact"}, **values}

    def _to_answer(self, kind: Kind, result: dict[str, Any]) -> Answer:
        if result["success"]:
            return Saved(result["id"])
        error = result["errors"][0]
        if error["statusCode"] == "UNABLE_TO_LOCK_ROW":
            return Busy()
        if kind == "deleted" and error["statusCode"] in ALREADY_GONE:
            return Saved()
        return Refused(error["statusCode"], error["message"])

    # ---------- the daily limit ----------

    def _call(self, method: str, path: str, **request: Any) -> Any:
        if self.clock() < self.rest_until:
            raise TryLater("close to the daily call limit")
        status, headers, body = self.caller.call(method, path, **request)
        if status == 403 and body[0]["errorCode"] == "REQUEST_LIMIT_EXCEEDED":
            raise TryLater("out of API calls for today")
        if status != 200:
            raise RuntimeError(body)
        # Every reply says how many of today's calls are used, like "api-usage=120/15000".
        used, allowed = headers["Sforce-Limit-Info"].removeprefix("api-usage=").split("/")
        if int(used) >= int(allowed) * OUR_SHARE:
            self.rest_until = self.clock() + REST_SECONDS
        return body

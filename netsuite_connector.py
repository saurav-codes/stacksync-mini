"""netsuite_connector.py: everything the sync needs to know about NetSuite, and nothing else.

It has the same five things as salesforce_connector.py. What is different about NetSuite:

  - we read with SQL text (NetSuite calls it SuiteQL)
  - deleted contacts are not flagged. They move to another list, so we read two lists
  - one write call takes one contact, not 200
  - the limit is how many calls run at the same time, not how many we make in a day
"""
import time

from calls import Caller
from fake_netsuite import CONTACT, SUITEQL

# Our column name -> NetSuite's field name. NetSuite writes it in lower case when we read.
FIELDS = {"first_name": "firstName", "last_name": "lastName", "email": "email", "phone": "phone"}
TIME = "'YYYY-MM-DD HH24:MI:SS'"   # without this, NetSuite gives the day but not the time
SUBSIDIARY = {"id": "1"}           # the company inside NetSuite that new contacts belong to


class NetSuiteConnector:
    name = "netsuite"
    batch = 1
    lists = ["contacts", "deleted"]

    def __init__(self, ns, clock, page_size=1000, **options):
        self.clock, self.page_size = clock, page_size
        self.caller = Caller(ns.request, **options)   # it waits and tries again on "too many calls at once"

    def changes_after(self, name, bookmark):
        # Same idea as Salesforce: leave the current second for the next pull.
        this_second = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(self.clock()))
        while True:
            query = self._deleted_query(bookmark) if name == "deleted" else self._contacts_query(bookmark)
            status, _, page = self.caller.call("POST", SUITEQL, {"limit": self.page_size}, {"q": query},
                                               {"Prefer": "transient"})
            if status != 200:
                raise RuntimeError(page)
            ready = [r for r in page["items"] if r["changed"] < this_second]
            yield [self._to_ours(r, name == "deleted") for r in ready]
            if not page["hasMore"] or len(ready) < len(page["items"]):
                return
            # Ask again from the last contact we read. A page number would shift when contacts change.
            bookmark = ready[-1]["changed"], ready[-1]["id"]

    def _contacts_query(self, bookmark):
        where = f" WHERE {self._after('lastmodifieddate', 'id', bookmark)}" if bookmark else ""
        return (f"SELECT id, firstname, lastname, email, phone, externalid, TO_CHAR(lastmodifieddate, {TIME})"
                f" AS changed FROM contact{where} ORDER BY lastmodifieddate, id")

    def _deleted_query(self, bookmark):
        where = f" AND ({self._after('deleteddate', 'recordid', bookmark)})" if bookmark else ""
        return (f"SELECT recordid AS id, TO_CHAR(deleteddate, {TIME}) AS changed FROM deletedrecord"
                f" WHERE scriptid = 'contact'{where} ORDER BY deleteddate, recordid")

    def _after(self, date, number, bookmark):
        t = f"TO_DATE('{bookmark[0]}', {TIME})"
        return f"{date} > {t} OR ({date} = {t} AND {number} > {bookmark[1]})"

    def _to_ours(self, record, deleted):
        return {"id": record["id"], "deleted": deleted, "bookmark": (record["changed"], record["id"]),
                "key": record.get("externalid"), "values": [record.get(f.lower()) for f in FIELDS.values()]}

    def write(self, kind, contacts):
        contact = contacts[0]      # batch is 1
        if kind == "deleted":
            status, headers, body = self.caller.call("DELETE", f"{CONTACT}/{contact['id']}")
        else:
            record = {FIELDS[f]: v for f, v in contact["values"].items()}
            if kind == "created":
                # PUT with "eid:" is "create or update" by our key, so sending this twice still makes one.
                status, headers, body = self.caller.call("PUT", f"{CONTACT}/eid:{contact['key']}", None,
                                                         {**record, "subsidiary": SUBSIDIARY})
            else:
                status, headers, body = self.caller.call("PATCH", f"{CONTACT}/{contact['id']}", None, record)
        if status == 204:          # it worked. The reply has no body, and the id is at the end of a link
            return [("ok", headers["Location"].split("/")[-1] if kind != "deleted" else None)]
        if status not in (400, 404):
            raise RuntimeError(body)
        error = body["o:errorDetails"][0]
        if kind == "deleted" and status == 404:
            return [("ok", None)]  # already gone
        return [("refused", (error["o:errorCode"], error["detail"]))]

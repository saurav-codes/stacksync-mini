"""salesforce_connector.py: everything the sync needs to know about Salesforce, and nothing else.

A connector is a translator. The sync engine speaks one simple language, and each connector turns
it into the calls one app understands. Every connector has the same three things:

  name                     how this app is called in our tables
  changes_after(bookmark)  gives pages of contacts that changed after the bookmark, oldest first
  write(kind, contacts)    creates, updates or deletes contacts, and says what happened to each
"""
from fake_salesforce import API, to_api_time
from sync_engine import OutOfCalls

# Our column name -> Salesforce's field name.
FIELDS = {"first_name": "FirstName", "last_name": "LastName", "email": "Email", "phone": "Phone"}
ALREADY_GONE = ("ENTITY_IS_DELETED", "INVALID_CROSS_REFERENCE_KEY")   # in the recycle bin, or gone for good


class SalesforceConnector:
    name = "salesforce"
    batch = 200        # the most records Salesforce takes in one write call

    def __init__(self, sf, clock, page_size=2000):
        self.sf, self.clock, self.page_size = sf, clock, page_size
        self.calls = 0

    def _call(self, *request):
        status, _, body = self.sf.request(*request)
        if status == 403 and body[0]["errorCode"] == "REQUEST_LIMIT_EXCEEDED":
            raise OutOfCalls
        if status != 200:
            raise RuntimeError(body)
        self.calls += 1
        return body

    def changes_after(self, bookmark):
        soql = f"SELECT Id, {', '.join(FIELDS.values())}, External_Id__c, IsDeleted, SystemModstamp FROM Contact"
        if bookmark:
            # Time alone is not enough: thousands of contacts can share one second.
            t, last_id = bookmark[0][:19] + "Z", bookmark[1]
            soql += f" WHERE SystemModstamp > {t} OR (SystemModstamp = {t} AND Id > '{last_id}')"
        soql += " ORDER BY SystemModstamp, Id"

        # Contacts stamped in the current second are left for the next pull. More can still get this
        # same second, some with a smaller Id than our bookmark, and we would skip them.
        this_second = to_api_time(self.clock())

        # /queryAll, not /query: it is the only one that shows deleted contacts.
        page = self._call("GET", f"{API}/queryAll", {"q": soql}, None,
                          {"Sforce-Query-Options": f"batchSize={self.page_size}"})
        while True:
            ready = [r for r in page["records"] if r["SystemModstamp"] < this_second]
            yield [self._to_ours(r) for r in ready]
            if page["done"] or len(ready) < len(page["records"]):
                return
            page = self._call("GET", page["nextRecordsUrl"])

    def _to_ours(self, record):
        key = record["External_Id__c"] or ""
        return {"id": record["Id"], "deleted": record["IsDeleted"],
                "bookmark": (record["SystemModstamp"], record["Id"]),
                "db_id": int(key[3:]) if key.startswith("db-") else None,   # set when we created it
                "values": [record[f] for f in FIELDS.values()]}

    def write(self, kind, contacts):
        url = f"{API}/composite/sobjects"
        if kind == "deleted":
            results = self._call("DELETE", url, {"ids": ",".join(c["id"] for c in contacts)})
        else:
            records = [{"attributes": {"type": "Contact"}, **{FIELDS[f]: v for f, v in c["values"].items()}}
                       for c in contacts]
            for record, c in zip(records, contacts):
                if kind == "created":
                    # The key comes from our own row id, so sending this twice still makes one contact.
                    record["External_Id__c"] = f"db-{c['db_id']}"
                else:
                    record["Id"] = c["id"]
            if kind == "created":
                url += "/Contact/External_Id__c"
            results = self._call("PATCH", url, None, {"records": records})
        return [self._answer(kind, r) for r in results]   # in the order we sent them

    def _answer(self, kind, result):
        """One of: ("ok", id), ("busy", None), ("refused", (code, message))."""
        if result["success"]:
            return "ok", result["id"]
        error = result["errors"][0]
        if error["statusCode"] == "UNABLE_TO_LOCK_ROW":
            return "busy", None
        if kind == "deleted" and error["statusCode"] in ALREADY_GONE:
            return "ok", None
        return "refused", (error["statusCode"], error["message"])

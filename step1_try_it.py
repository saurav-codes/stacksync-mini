"""Run: python step1_try_it.py
Shows each Salesforce behaviour the sync will have to handle."""
import calendar
from fake_salesforce import FakeSalesforce, API


class Clock:
    """A clock we can move by hand, so we can make records share a second."""
    def __init__(self):
        self.now = calendar.timegm((2026, 12, 16, 10, 0, 0))
    def __call__(self):
        return self.now


def title(text):
    print(f"\n=== {text} ===")


clock = Clock()
sf = FakeSalesforce(daily_limit=50, clock=clock)

title("1. Load 2,500 contacts in one import: they all share one SystemModstamp")
sf.admin_seed(2500)
status, headers, page = sf.request("GET", f"{API}/query",
                                   params={"q": "SELECT Id, Name, Email, SystemModstamp FROM Contact "
                                                "ORDER BY SystemModstamp, Id"},
                                   headers={"Sforce-Query-Options": "batchSize=1000"})
print("first record:", page["records"][0])
print("totalSize:", page["totalSize"], "| this page:", len(page["records"]), "| done:", page["done"])
print("nextRecordsUrl:", page["nextRecordsUrl"])
pages, stamps = 1, {r["SystemModstamp"] for r in page["records"]}
while not page["done"]:
    status, headers, page = sf.request("GET", page["nextRecordsUrl"])   # each page is one more API call
    pages += 1
    stamps |= {r["SystemModstamp"] for r in page["records"]}
print("pages read:", pages, "| distinct SystemModstamp values in 2,500 rows:", len(stamps),
      "(so a cursor needs Id as a tiebreak)")

title("2. Bulk writes: 201 records is refused, 200 is the cap")
too_many = [{"attributes": {"type": "Contact"}, "LastName": f"X{i}"} for i in range(201)]
print(sf.request("POST", f"{API}/composite/sobjects", body={"records": too_many})[2])

title("3. allOrNone = false: the good records go in, the bad one fails alone")
clock.now += 1
batch = [{"attributes": {"type": "Contact"}, "LastName": "Ok", "Email": "ok@example.com"},
         {"attributes": {"type": "Contact"}, "LastName": "Bad", "Email": "not-an-email"},
         {"attributes": {"type": "Contact"}, "Email": "nolastname@example.com"}]
for r in sf.request("POST", f"{API}/composite/sobjects", body={"allOrNone": False, "records": batch})[2]:
    print(r)

title("4. allOrNone = true: one bad record rolls back the whole call")
for r in sf.request("POST", f"{API}/composite/sobjects", body={"allOrNone": True, "records": batch})[2]:
    print(r)

title("5. Name is read-only (computed from FirstName + LastName)")
some_id = page["records"][0]["Id"]
print(sf.request("PATCH", f"{API}/composite/sobjects",
                 body={"records": [{"attributes": {"type": "Contact"}, "Id": some_id, "Name": "New Name"}]})[2])

title("6. Upsert by External_Id__c: same call twice, still one record")
rec = {"attributes": {"type": "Contact"}, "External_Id__c": "app-9001", "LastName": "Upserted"}
print(sf.request("PATCH", f"{API}/composite/sobjects/Contact/External_Id__c", body={"records": [rec]})[2])
print(sf.request("PATCH", f"{API}/composite/sobjects/Contact/External_Id__c", body={"records": [rec]})[2])

title("7. UNABLE_TO_LOCK_ROW: some updates fail, a retry gets them through")
sf.lock_error_rate = 0.4
ids = [r["Id"] for r in page["records"][:10]]
updates = [{"attributes": {"type": "Contact"}, "Id": i, "Phone": "555-0000"} for i in ids]
results = sf.request("PATCH", f"{API}/composite/sobjects", body={"records": updates})[2]
failed = [u for u, r in zip(updates, results) if not r["success"]]
print("first try:", len(ids) - len(failed), "ok,", len(failed), "locked")
sf.lock_error_rate = 0.0
results = sf.request("PATCH", f"{API}/composite/sobjects", body={"records": failed})[2]
print("retry:", sum(r["success"] for r in results), "ok")

title("8. Deletes: /query hides them, /queryAll shows IsDeleted = true")
clock.now += 1
print(sf.request("DELETE", f"{API}/composite/sobjects", params={"ids": ids[0]})[2])
q = "SELECT Id, IsDeleted FROM Contact WHERE SystemModstamp >= 2026-12-16T10:00:02Z ORDER BY SystemModstamp, Id"
print("query:   ", sf.request("GET", f"{API}/query", params={"q": q})[2]["records"])
print("queryAll:", sf.request("GET", f"{API}/queryAll", params={"q": q})[2]["records"])

title("9. Automation moves SystemModstamp but not LastModifiedDate")
clock.now += 60
sf.admin_automation_touch(ids[1])
q = "SELECT Id, LastModifiedDate, SystemModstamp FROM Contact WHERE SystemModstamp >= 2026-12-16T10:01:00Z ORDER BY SystemModstamp, Id"
print(sf.request("GET", f"{API}/query", params={"q": q})[2]["records"])

title("10. Daily API allowance: every call counts, then HTTP 403")
status = 200
while status == 200:
    status, headers, body = sf.request("GET", f"{API}/limits")
print(status, headers, body)

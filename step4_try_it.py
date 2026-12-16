"""Run: uv run step4_try_it.py
Salesforce <-> Postgres <-> NetSuite. Postgres sits in the middle."""
import calendar
import random
from fake_netsuite import FakeNetSuite
from fake_salesforce import FakeSalesforce
from netsuite_connector import NetSuiteConnector
from salesforce_connector import SalesforceConnector
from sync_engine import SyncEngine, connect, reset_tables

random.seed(1)   # waits have a random part. This gives the same waits every time we run the demo.


class Clock:
    """A clock we can move by hand."""
    def __init__(self):
        self.now = calendar.timegm((2026, 12, 16, 10, 0, 0))
    def __call__(self):
        return self.now


def title(text):
    print(f"\n=== {text} ===")

def sync():
    """One round: first bring in the news from both apps, then send the news out to both."""
    clock.now += 5
    for step in ("pull", "push"):
        for engine in (salesforce, netsuite):
            did = {what: n for what, n in getattr(engine, step)().items() if n}   # zeros are left out
            print(f"  {step} {engine.app}: {did}")
    clock.now += 5

def show(db_id):
    """Look straight into all three places, without API calls."""
    ids = dict(app.execute("SELECT app, app_id FROM id_map WHERE db_id = %s", (db_id,)).fetchall())
    print(f"  contact {db_id}")
    print("    Salesforce:", sf.db.execute("SELECT FirstName, LastName, Email, Phone FROM contact WHERE Id = ?"
                                           " AND IsDeleted = 0", (ids.get("salesforce"),)).fetchone())
    print("    Postgres:  ", app.execute("SELECT first_name, last_name, email, phone FROM contacts WHERE id = %s"
                                         " AND NOT deleted", (db_id,)).fetchone())
    print("    NetSuite:  ", ns.db.execute("SELECT firstname, lastname, email, phone FROM contact WHERE id = ?",
                                           (ids.get("netsuite"),)).fetchone())

def id_in(engine, db_id):
    return app.execute("SELECT app_id FROM id_map WHERE app = %s AND db_id = %s", (engine.app, db_id)).fetchone()[0]


clock = Clock()
sf, ns = FakeSalesforce(clock=clock), FakeNetSuite(clock=clock)
reset_tables("salesforce", "netsuite")
no_wait = {"sleep": lambda seconds: print(f"    wait {seconds:.1f} seconds (we only print it)")}
salesforce = SyncEngine(SalesforceConnector(sf, clock, **no_wait))
netsuite = SyncEngine(NetSuiteConnector(ns, clock, **no_wait))
app = connect()   # the customer's app: its own connection to Postgres

title("1. Three contacts in Salesforce. They reach Postgres, then NetSuite")
sf.admin_seed(3)
sync()
show(1)

title("2. Someone in NetSuite changes a phone. It reaches Salesforce")
ns.admin_user_edit(id_in(netsuite, 1), phone="555-FROM-NETSUITE")
sync()
show(1)

title("3. Sync again with no news. Nothing is sent, so nothing goes round in circles")
sync()

title("4. Both apps change the same email. Salesforce owns email, so it wins")
sf.admin_user_edit(id_in(salesforce, 2), Email="from-salesforce@example.com")
ns.admin_user_edit(id_in(netsuite, 2), email="from-netsuite@example.com")
sync()
show(2)
print("  conflicts:", app.execute("SELECT app, field, kept, lost FROM conflicts").fetchall())

title("5. NetSuite says 'too many calls at once' for about 4 in 10 calls. We wait and try again")
app.execute("INSERT INTO contacts (first_name, last_name) SELECT 'New', n::text FROM generate_series(1, 5) n")
ns.concurrency_error_rate = 0.4
sync()
ns.concurrency_error_rate = 0.0
print("  contacts in NetSuite:", ns.db.execute("SELECT count(*) FROM contact").fetchone()[0])

title("6. NetSuite is down. Salesforce and Postgres keep working")
def down(*call):
    raise TimeoutError
netsuite.connector.caller.request = down
sf.admin_user_edit(id_in(salesforce, 3), Phone="555-WHILE-DOWN")
sync()
show(3)
print("  rows waiting for NetSuite:", app.execute("SELECT count(DISTINCT db_id) FROM changes"
                                                  " WHERE app = 'netsuite'").fetchone()[0])
print("NetSuite is back:")
netsuite.connector.caller.request = ns.request
sync()
show(3)

title("7. NetSuite allows a contact with no last name. Salesforce does not")
ns.admin_user_edit(None, firstName="Cher", subsidiary={"id": "1"})
sync()
print("  issues:", app.execute("SELECT app, db_id, code FROM issues").fetchall())
print("Someone adds the last name in NetSuite:")
new_id = ns.db.execute("SELECT id FROM contact WHERE firstname = 'Cher'").fetchone()[0]
ns.admin_user_edit(new_id, lastName="Sarkisian")
sync()
print("  issues:", app.execute("SELECT app, db_id, code FROM issues").fetchall())
show(9)

title("8. A contact is deleted in Salesforce. NetSuite deletes it, Postgres only marks it")
sf.request("DELETE", "/composite/sobjects", {"ids": id_in(salesforce, 2)})
sync()
show(2)
print("  Postgres still has the row, marked deleted:",
      app.execute("SELECT deleted FROM contacts WHERE id = 2").fetchone()[0])

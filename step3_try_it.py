"""Run: uv run step3_try_it.py
Shows the push half and what makes the sync two-way: no bouncing back, conflicts, retries, issues."""
import calendar
from database import connect, reset_tables
from fake_salesforce import FakeSalesforce
from salesforce_connector import SalesforceConnector
from sync_engine import SyncEngine


class Clock:
    """A clock we can move by hand."""
    def __init__(self):
        self.now = calendar.timegm((2026, 12, 16, 10, 0, 0))
    def __call__(self):
        return self.now


def title(text):
    print(f"\n=== {text} ===")


def pull():
    clock.now += 5           # pull() leaves rows from the current second for later
    print("pull:", engine.pull())


def push():
    print("push:", engine.push())


def edit(db_id, **values):
    """The customer's app changes a row in its own database."""
    sets = ", ".join(f"{k} = %s" for k in values)
    app.execute(f"UPDATE contacts SET {sets} WHERE id = %s", [*values.values(), db_id])


def sf_id(db_id):
    return engine.db.execute("SELECT app_id FROM id_map WHERE db_id = %s", (db_id,)).fetchone()[0]


def show(db_id):
    """Look straight into both databases, without using API calls."""
    print("  database:  ", engine.db.execute("SELECT first_name, last_name, email, phone FROM contacts"
                                             " WHERE id = %s", (db_id,)).fetchone())
    print("  salesforce:", sf.db.execute("SELECT FirstName, LastName, Email, Phone FROM contact"
                                         " WHERE Id = ?", (sf_id(db_id),)).fetchone())


clock = Clock()
sf = FakeSalesforce(clock=clock)
reset_tables("salesforce")
engine = SyncEngine(SalesforceConnector(sf, clock, sleep=lambda seconds: None))
app = connect()   # the customer's app: its own connection to Postgres

title("1. The app adds 450 contacts: push sends them in 3 calls (200 + 200 + 50)")
app.cursor().executemany("INSERT INTO contacts (first_name, last_name, email, phone) VALUES (%s,%s,%s,%s)",
                         [("App", str(i), f"app{i}@example.com", f"555-{i:04d}") for i in range(1, 451)])
push()
print("contacts in Salesforce:", sf.db.execute("SELECT count(*) FROM contact").fetchone()[0])

title("2. No bouncing back, push then pull: our own 450 writes come back and are skipped")
pull()
push()
print("0 API calls in that push: nothing bounces back")

title("3. No bouncing back, pull then push: a Salesforce edit reaches the database and is not sent back")
sf.admin_user_edit(sf_id(1), Phone="555-REP")
pull()
push()
show(1)

title("4. 40 rows edited while Salesforce has lock errors: only the locked ones are retried")
for db_id in range(101, 141):
    edit(db_id, phone="555-MOVED")
sf.lock_error_rate = 0.3
push()
sf.lock_error_rate = 0.0
print("rows with the new phone in Salesforce:",
      sf.db.execute("SELECT count(*) FROM contact WHERE Phone = '555-MOVED'").fetchone()[0])

title("5. Bad data becomes an issue once, and goes out again after it is fixed")
edit(2, email="not-an-email")
push()
print("issues:", engine.db.execute("SELECT db_id, code, message FROM issues").fetchall())
print("push again, row not fixed:")
push()
edit(2, email="fixed@example.com")
print("push again, row fixed:")
push()
print("issues:", engine.db.execute("SELECT * FROM issues").fetchall())

title("6. Both sides edit the same contact, different fields: both edits survive")
pull()                       # first take in our own writes from steps 4 and 5
sf.admin_user_edit(sf_id(3), Email="rep@example.com")
edit(3, phone="555-APP")
pull()
push()
show(3)

title("7. Both sides edit the same fields: Salesforce owns Email, the database owns Phone")
sf.admin_user_edit(sf_id(4), Email="rep@example.com", Phone="555-REP")
edit(4, email="app@example.com", phone="555-APP")
pull()
push()
show(4)
print("conflicts (app, db_id, field, winner, kept, lost):")
for row in engine.db.execute("SELECT * FROM conflicts"):
    print(" ", row)

title("8. The app flags a contact as deleted: push deletes it in Salesforce, and our own delete is skipped when it comes back")
gone = sf_id(5)
edit(5, deleted=True)
push()
print("IsDeleted in Salesforce:", sf.db.execute("SELECT IsDeleted FROM contact WHERE Id = ?", (gone,)).fetchone()[0])
pull()

title("9. The app removes a row completely: the trigger still tells us, and Salesforce follows")
gone = sf_id(6)
app.execute("DELETE FROM contacts WHERE id = 6")
print("changes table:", engine.db.execute("SELECT * FROM changes").fetchall())
push()
print("IsDeleted in Salesforce:", sf.db.execute("SELECT IsDeleted FROM contact WHERE Id = ?", (gone,)).fetchone()[0])

title("10. Nothing left to do on either side")
pull()
push()

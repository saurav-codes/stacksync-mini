"""Run: uv run step2_try_it.py
Shows the pull half of the sync: Salesforce -> Postgres."""
import calendar
from database import reset_tables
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


def rows(engine, where="true"):
    return engine.db.execute(f"SELECT id, first_name, last_name, phone, deleted FROM contacts WHERE {where}").fetchall()


clock = Clock()
sf = FakeSalesforce(daily_limit=2, clock=clock)
reset_tables("salesforce")
engine = SyncEngine(SalesforceConnector(sf, clock, page_size=1000))
sf.admin_seed(2500)          # one import: 2,500 contacts, all with the same SystemModstamp
clock.now += 5

title("1. First load, but Salesforce only allows 2 API calls today")
print(engine.pull())
print("rows in database:", len(rows(engine)), "| bookmark:", engine.db.execute("SELECT changed_at, app_id FROM bookmark").fetchone())

title("2. Next day: the load continues from the bookmark, inside a group of rows that share one second")
sf.used, sf.daily_limit = 0, 15000
clock.now += 24 * 3600
print(engine.pull())
print("rows in database:", len(rows(engine)), "| id_map rows:", engine.db.execute("SELECT count(*) FROM id_map").fetchone()[0])

title("3. Nothing changed: one cheap call, no writes")
print(engine.pull())

title("4. A sales rep edits a contact in Salesforce")
sf_id, db_id = engine.db.execute("SELECT app_id, db_id FROM id_map WHERE db_id = 7").fetchone()
sf.admin_user_edit(sf_id, Phone="555-NEW")
clock.now += 5
print(engine.pull())
print("database row:", rows(engine, "id = 7"))

title("5. Automation touches a row: Salesforce reports it, but no synced value changed, so nothing is written")
sf.admin_automation_touch(sf_id)
clock.now += 5
print(engine.pull())

title("6. The contact is deleted in Salesforce: the database row is flagged, not removed")
sf.request("DELETE", "/composite/sobjects", params={"ids": sf_id})
clock.now += 5
print(engine.pull())
print("database row:", rows(engine, "id = 7"))

title("7. An edit in the current second waits one pull, so same-second rows are never skipped")
other = engine.db.execute("SELECT app_id FROM id_map WHERE db_id = 8").fetchone()[0]
sf.admin_user_edit(other, Phone="555-LATE")
print("same second:", engine.pull())
clock.now += 1
print("one second later:", engine.pull())

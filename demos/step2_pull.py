"""Run: uv run demos/step2_pull.py
Shows the pull half of the sync: Salesforce -> Postgres."""

from typing import Any, LiteralString

from common import Clock, one_value, title

from stacksync_mini.connectors.salesforce import SalesforceConnector
from stacksync_mini.database import reset_tables
from stacksync_mini.engine import SyncEngine
from stacksync_mini.fakes.salesforce import FakeSalesforce


def rows(engine: SyncEngine, where: LiteralString = "true") -> list[Any]:
    return engine.db.execute(
        f"SELECT id, first_name, last_name, phone, deleted FROM contacts WHERE {where}"
    ).fetchall()


clock = Clock()
sf = FakeSalesforce(daily_limit=2, clock=clock)
reset_tables("salesforce")
engine = SyncEngine(SalesforceConnector(sf, clock, page_size=1000))
sf.admin_seed(2500)  # one import: 2,500 contacts, all with the same SystemModstamp
clock.now += 5

title("1. First load, but Salesforce only allows 2 API calls today")
print(engine.pull())
print(
    "rows in database:",
    len(rows(engine)),
    "| last read:",
    engine.db.execute("SELECT changed_at, app_id FROM last_read").fetchone(),
)

title("2. Next day: the load goes on from the last contact it read, inside rows that share one second")
sf.used, sf.daily_limit = 0, 15000
clock.now += 24 * 3600
print(engine.pull())
print(
    "rows in database:",
    len(rows(engine)),
    "| id_map rows:",
    one_value(engine.db.execute("SELECT count(*) FROM id_map")),
)

title("3. Nothing changed: one cheap call, no writes")
print(engine.pull())

title("4. A sales rep edits a contact in Salesforce")
sf_id = one_value(engine.db.execute("SELECT app_id FROM id_map WHERE db_id = 7"))
sf.admin_user_edit(sf_id, Phone="555-NEW")
clock.now += 5
print(engine.pull())
print("database row:", rows(engine, "id = 7"))

title(
    "5. Automation touches a row: Salesforce reports it, but no synced value changed, so nothing is written"
)
sf.admin_automation_touch(sf_id)
clock.now += 5
print(engine.pull())

title("6. The contact is deleted in Salesforce: the database row is flagged, not removed")
sf.request("DELETE", "/composite/sobjects", params={"ids": sf_id})
clock.now += 5
print(engine.pull())
print("database row:", rows(engine, "id = 7"))

title("7. An edit in the current second waits one pull, so same-second rows are never skipped")
other = one_value(engine.db.execute("SELECT app_id FROM id_map WHERE db_id = 8"))
sf.admin_user_edit(other, Phone="555-LATE")
print("same second:", engine.pull())
clock.now += 1
print("one second later:", engine.pull())

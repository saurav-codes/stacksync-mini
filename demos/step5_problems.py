"""Run: uv run demos/step5_problems.py
Breaks the sync in 8 ways, on purpose, and shows how it gets back on its feet."""

import random
from collections.abc import Callable
from typing import Any

from common import Clock, edit_row, one_value, print_wait

from stacksync_mini.calls import Reply
from stacksync_mini.connectors.salesforce import SalesforceConnector
from stacksync_mini.database import connect, reset_tables
from stacksync_mini.engine import SyncEngine
from stacksync_mini.fakes.salesforce import FakeSalesforce

random.seed(1)  # waits have a random part. This gives the same waits every time we run the demo.


def problem(title: str, wrong: str, does: str, daily_limit: int = 15000) -> None:
    """Print the story, then start clean: empty tables, a new Salesforce, a new sync."""
    global clock, sf, engine, app
    print(f"\n=== {title} ===\nGoes wrong: {wrong}\nSync does:  {does}")
    clock = Clock()
    sf = FakeSalesforce(clock=clock, daily_limit=daily_limit)
    reset_tables("salesforce")
    engine = new_engine()
    app = connect()


def new_engine() -> SyncEngine:
    return SyncEngine(
        SalesforceConnector(
            sf,
            clock,
            page_size=200,
            sleep=print_wait,
        )
    )


# Every problem replaces these four with new ones.
clock = Clock()
sf = FakeSalesforce(clock=clock)
engine = new_engine()
app = connect()  # the customer's app: its own connection to Postgres


def use(request: Callable[..., Reply]) -> None:
    """From now on, every call to Salesforce goes through this function."""
    engine.connector.caller.request = request


def pull() -> None:
    clock.now += 5  # pull() leaves rows from the current second for later
    print("  pull:", {what: n for what, n in engine.pull().items() if n})  # zeros are left out


def push() -> None:
    print("  push:", {what: n for what, n in engine.push().items() if n})
    count()


def add(n: int) -> None:
    """The customer's app adds n contacts to its own database."""
    app.cursor().executemany(
        "INSERT INTO contacts (first_name, last_name, email, phone) VALUES (%s,%s,%s,%s)",
        [("App", str(i), f"app{i}@example.com", f"555-{i:04d}") for i in range(1, n + 1)],
    )


def sf_id(db_id: int) -> Any:
    return one_value(app.execute("SELECT app_id FROM id_map WHERE db_id = %s", (db_id,)))


def count() -> None:
    """Proof: look straight into both databases, without API calls."""
    print(
        "  proof: database has",
        one_value(app.execute("SELECT count(*) FROM contacts")),
        "| Salesforce has",
        one_value(sf.db.execute("SELECT count(*) FROM contact")),
        "| rows push must still check:",
        one_value(app.execute("SELECT count(DISTINCT db_id) FROM changes")),
    )


def show(db_id: int) -> None:
    """Proof: one contact, read from both sides."""
    ours = app.execute("SELECT email, phone FROM contacts WHERE id = %s", (db_id,)).fetchone()
    theirs = sf.db.execute("SELECT Email, Phone FROM contact WHERE Id = ?", (sf_id(db_id),)).fetchone()
    print(f"  proof: contact {db_id}: database {ours} | Salesforce {theirs}")


def issues() -> None:
    print("  proof: issues:", app.execute("SELECT db_id, message FROM issues").fetchall())


problem(
    "1. No reply",
    "Salesforce saves our 3 new contacts, but its answer gets lost.",
    "It sends them again with the same keys. Salesforce sees it has them.",
)


def lose_first_answer(*call: Any) -> Reply:
    answer = sf.request(*call)  # Salesforce does the work
    if sf.used == 1:
        count()  # they are in, but we don't know it yet
        raise TimeoutError  # the answer never gets to us
    return answer


add(3)
use(lose_first_answer)
push()
print("  proof: calls that got to Salesforce:", sf.used)

problem(
    "2. Too busy",
    "Salesforce says 429, 'too many calls', two times.",
    "It waits about 1 second, then about 2, and tries again.",
)
busy = [429, 429]


def busy_twice(*call: Any) -> Reply:
    return (busy.pop(), {}, None) if busy else sf.request(*call)


add(3)
use(busy_twice)
push()

problem(
    "3. Down",
    "Salesforce does not answer for the whole run.",
    "It tries 5 times, then stops. The list of rows to send stays in Postgres.",
)


def down(*call: Any) -> Reply:
    raise TimeoutError


add(3)
use(down)
push()
print("Salesforce is back. Next run:")
use(sf.request)
push()

problem(
    "4. Daily limit",
    "2000 contacts need 10 calls. The customer has only 10 for the whole day.",
    "It stops at 90%. The calls left are for the customer's other tools.",
    daily_limit=10,
)
add(2000)
push()
print("  proof: calls used:", sf.used, "of", sf.daily_limit)
print("The next day, the used calls go back to 0. Next run:")
sf.used = 0
clock.now += 24 * 3600
push()

problem(
    "5. Bad contact",
    "1 of 200 contacts has an email with no @. Salesforce says no to it.",
    "The other 199 go in. The bad one goes on a list for a person to fix.",
)
add(200)
edit_row(app, 7, email="not-an-email")
push()
issues()
print("A person fixes the email. Next run:")
edit_row(app, 7, email="fixed@example.com")
push()
issues()

problem(
    "6. Crash",
    "We read pages of 200. Contact 300 has a broken letter, and the sync dies there.",
    "It saves a whole page or none of it. So the first half of page 2 is thrown away.",
)


def break_contact_300(*call: Any) -> Reply:
    status, headers, page = sf.request(*call)
    if sf.used == 2:  # page 2 holds contacts 201 to 400
        page["records"][99]["FirstName"] = "User\x00"  # Postgres can't store this letter
    return status, headers, page


sf.admin_seed(500)
use(break_contact_300)
try:
    pull()
except Exception as crash:
    print("  CRASH:", crash)
print("  proof: last row number used:", one_value(app.execute("SELECT last_value FROM contacts_id_seq")))
count()
print("We start the sync again. The letter is fine this time. Next run:")
engine = new_engine()
pull()
push()  # these rows came from Salesforce, so push checks them and sends nothing

problem(
    "7. Both sides edit",
    "A sales rep and the customer's app edit the same contact before we sync.",
    "It looks at each field. Salesforce owns email, the database owns phone.",
)
add(2)
push()
pull()
print("Contact 1: the rep edits the email, the app edits the phone. Contact 2: both edit both.")
sf.admin_user_edit(sf_id(1), Email="rep@example.com")
edit_row(app, 1, phone="555-APP")
sf.admin_user_edit(sf_id(2), Email="rep@example.com", Phone="555-REP")
edit_row(app, 2, email="app@example.com", phone="555-APP")
pull()
push()
show(1)
show(2)
for db_id, field, winner, kept, lost in app.execute("SELECT db_id, field, winner, kept, lost FROM conflicts"):
    print(f"  proof: contact {db_id}, {field}: {winner} wins, kept {kept}, lost {lost}")

problem(
    "8. Edit during the send",
    "We send phone 555-OLD. Before the answer comes, the app makes it 555-NEW.",
    "It crosses off only the edit it sent. The new edit stays on the list.",
)


def edit_during_call(*call: Any) -> Reply:
    edit_row(app, 1, phone="555-NEW")
    return sf.request(*call)


add(1)
edit_row(app, 1, phone="555-OLD")
use(edit_during_call)
push()
show(1)
print("Next run:")
use(sf.request)
pull()
push()
show(1)

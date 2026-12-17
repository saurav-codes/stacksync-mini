"""Run: uv run demos/walkthrough.py
The sync, one step at a time. Press Enter to go to the next step.

It is the same code as everywhere else: engine.pull() and engine.push(), called one by one in the
order sync() calls them. After each step it prints the three places and our own tables, and marks
in yellow what that step changed. Every API call is printed the moment it is made."""

import random
import sys
from typing import Any

from common import Clock, edit_row

from stacksync_mini.calls import Reply
from stacksync_mini.connectors.netsuite import NetSuiteConnector
from stacksync_mini.connectors.salesforce import SalesforceConnector
from stacksync_mini.database import connect, reset_tables
from stacksync_mini.engine import Report, SyncEngine
from stacksync_mini.fakes.netsuite import FakeNetSuite
from stacksync_mini.fakes.salesforce import FakeSalesforce

random.seed(1)
PAUSE = sys.stdout.isatty() and "--no-pause" not in sys.argv
COLOR = sys.stdout.isatty()
PEOPLE = [("Ada", "Lovelace", "ada@acme.com", "555-0001"), ("Bob", "Marley", "bob@acme.com", "555-0002")]
STEPS = 10

type Snapshot = dict[str, list[str]]  # a line of a table -> its cells


def yellow(text: str) -> str:
    return f"\033[33;1m{text}\033[0m" if COLOR else f"*{text}*"


def bold(text: str) -> str:
    return f"\033[1m{text}\033[0m" if COLOR else text


class Walkthrough:
    def __init__(self) -> None:
        self.clock = Clock()
        self.sf, self.ns = FakeSalesforce(clock=self.clock), FakeNetSuite(clock=self.clock)
        reset_tables("salesforce", "netsuite")
        self.app = connect()  # the customer's app: its own connection to Postgres
        no_wait = lambda seconds: None  # noqa: E731
        sf_connector = SalesforceConnector(self.sf, self.clock, sleep=no_wait)
        ns_connector = NetSuiteConnector(self.ns, self.clock, sleep=no_wait)
        self.salesforce, self.netsuite = SyncEngine(sf_connector), SyncEngine(ns_connector)
        self.step = 0
        self.before: dict[str, Snapshot] = {}

        # Start: two people in Postgres. Two silent rounds give them to both apps.
        for person in PEOPLE:
            self.app.execute(
                "INSERT INTO contacts (first_name, last_name, email, phone) VALUES (%s, %s, %s, %s)", person
            )
        for _ in range(2):
            self.pull(self.salesforce)
            self.pull(self.netsuite)
            self.push(self.salesforce)
            self.push(self.netsuite)
        self.app.execute("TRUNCATE conflicts, issues")
        self.before = self._snapshot()
        # From here on, every API call is printed.
        sf_connector.caller.request = self._printed("Salesforce", self.sf.request)
        ns_connector.caller.request = self._printed("NetSuite", self.ns.request)

    # ---------- the steps ----------

    def pull(self, engine: SyncEngine) -> Report:
        self.clock.now += 5  # time moves, so the last edit is no longer "this second"
        return engine.pull()

    def push(self, engine: SyncEngine) -> Report:
        return engine.push()

    def app_id(self, app: str, db_id: int) -> Any:
        row = self.app.execute("SELECT app_id FROM id_map WHERE app = %s AND db_id = %s", (app, db_id))
        found = row.fetchone()
        assert found
        return found[0]

    def title(self, text: str, why: str) -> None:
        if self.step and PAUSE:
            input(bold("\n  Press Enter for the next step "))
        self.step += 1
        print(f"\n{'=' * 100}\n{bold(f'STEP {self.step} of {STEPS}: {text}')}")
        for line in why.split("\n"):
            print(f"  {line}")
        print()

    def said(self, report: Report) -> None:
        shown = {what: n for what, n in report.items() if n and what != "stopped"}
        print(f"  It returned: {shown or 'nothing to do'}, stopped: {report['stopped']}")

    # ---------- what we print ----------

    def show(self) -> None:
        """Print the three places and our tables. Yellow: changed since the last step."""
        now = self._snapshot()
        for table, lines in now.items():
            print(f"\n  {bold(table)}")
            old = self.before.get(table, {})
            gone = [key for key in old if key not in lines]
            if not lines and not gone:
                print("    (empty)")
            widths = (
                [
                    max(len(cells[i]) for cells in lines.values()) + 2
                    for i in range(len(next(iter(lines.values()))))
                ]
                if lines
                else []
            )
            for key, cells in lines.items():
                changed = [key not in old or old[key][i] != cell for i, cell in enumerate(cells)]
                print("    " + "".join(pad(cell, widths[i], changed[i]) for i, cell in enumerate(cells)))
            for key in gone:
                print("    " + yellow(f"(crossed off) {'  '.join(old[key])}"))
        self.before = now

    def _snapshot(self) -> dict[str, Snapshot]:
        places: Snapshot = {"head": ["contact", "Salesforce", "Postgres", "NetSuite"]}
        for (db_id,) in self.app.execute("SELECT id FROM contacts ORDER BY id").fetchall():
            places[str(db_id)] = [f"row {db_id}", *self._three(db_id)]
        notes: Snapshot = {
            f"{app}{db_id}": [f"for {app}", f"row {db_id} changed"]
            for app, db_id in self.app.execute("SELECT DISTINCT app, db_id FROM changes ORDER BY 1, 2")
        }
        pairs: Snapshot = {
            f"{app}{db_id}": [app, f"row {db_id}", f"id {app_id}", f"last_synced {short(last)}"]
            for app, db_id, app_id, last in self.app.execute(
                "SELECT app, db_id, app_id, last_synced FROM id_map ORDER BY app, db_id"
            )
        }
        last_reads: Snapshot = {
            app: [app, f"after {changed_at[:19]}", f"id {app_id}"]
            for app, changed_at, app_id in self.app.execute(
                "SELECT app, changed_at, app_id FROM last_read WHERE list = 'contacts' ORDER BY app"
            )
        }
        conflicts: Snapshot = {
            f"{n}": [f"row {db_id}", field, f"kept {kept} ({winner})", f"lost {lost} (from {app})"]
            for n, (app, db_id, field, winner, kept, lost) in enumerate(
                self.app.execute("SELECT app, db_id, field, winner, kept, lost FROM conflicts")
            )
        }
        return {
            "The three places": places,
            "changes (notes the trigger wrote: rows push must look at)": notes,
            "id_map (which contact is which row, and what the app had last time)": pairs,
            "last_read (the last contact each pull read)": last_reads,
            "conflicts (the value that lost)": conflicts,
        }

    def _three(self, db_id: int) -> list[str]:
        ids: dict[str, str] = dict(
            self.app.execute("SELECT app, app_id FROM id_map WHERE db_id = %s", (db_id,)).fetchall()
        )
        sf = self.sf.db.execute(
            "SELECT FirstName, Email, Phone FROM contact WHERE Id = ? AND IsDeleted = 0",
            (ids.get("salesforce"),),
        ).fetchone()
        pg = self.app.execute(
            "SELECT first_name, email, phone FROM contacts WHERE id = %s", (db_id,)
        ).fetchone()
        ns = self.ns.db.execute(
            "SELECT firstname, email, phone FROM contact WHERE id = ?", (ids.get("netsuite"),)
        ).fetchone()
        return [" ".join(place) if place else "-" for place in (sf, pg, ns)]

    def _printed(self, app: str, request: Any) -> Any:
        def call(
            method: str,
            path: str,
            params: dict[str, Any] | None,
            body: dict[str, Any] | None,
            headers: dict[str, str] | None,
        ) -> Reply:
            reply: Reply = request(method, path, params, body, headers)
            asked = (params or {}).get("q") or (body or {}).get("q")
            print(f"  API call to {app}: {method} {path.split('/')[-1] or path}")
            if asked:
                print(f"      asks: ...{asked[asked.find(' FROM ') :][:150]}")
            elif body:
                print(f"      sends: {short_body(body)}")
            found = reply[2].get("records", reply[2].get("items")) if isinstance(reply[2], dict) else None
            answer = f"{len(found)} contact(s) changed" if found is not None else "done"
            print(f"      answer: HTTP {reply[0]}, {answer}")
            return reply

        return call


def pad(cell: str, width: int, changed: bool) -> str:
    """Pad by the length people see. Color codes take room but don't show."""
    return (yellow(cell) if changed else cell) + " " * (width - len(cell))


def short(values: list[str | None] | None) -> str:
    """The email and phone of last_synced, which is all the walkthrough changes."""
    return f"[{values[2]}, {values[3]}]" if values else "(waiting for the reply)"


def short_body(body: dict[str, Any]) -> str:
    records = body.get("records", [body])
    return str([{k: v for k, v in r.items() if k != "attributes"} for r in records])


def main() -> None:
    w = Walkthrough()
    ada = 1
    bob = 2

    w.title(
        "Everyone has the same two contacts",
        "Salesforce, Postgres and NetSuite agree. id_map links each app's id to our row.\n"
        "last_synced is what each app had the last time we read it or wrote to it.",
    )
    w.show()

    w.title(
        "A sales rep changes Ada's email in Salesforce",
        "Only Salesforce knows. Nothing is pushed to us: we have to go and ask.",
    )
    w.sf.admin_user_edit(w.app_id("salesforce", ada), Email="ada.new@acme.com")
    w.show()

    w.title(
        "Pull from Salesforce: what changed after the last contact we read?",
        "engine.pull() asks only for contacts changed after last_read (time + id, so none are skipped).\n"
        "The new value, the new last_synced and the new last_read are saved in ONE transaction.\n"
        "Saving the row fires the Postgres trigger: it writes one note per app, 'row 1 changed'.",
    )
    w.said(w.pull(w.salesforce))
    w.show()

    w.title(
        "Pull from NetSuite: nothing new",
        "sync() pulls every app before it pushes. We push to an app only if its pull caught up,\n"
        "so we never write over a change in the app that we have not read yet.",
    )
    w.said(w.pull(w.netsuite))
    w.show()

    w.title(
        "Push to Salesforce: the first echo check",
        "There is a note for Salesforce about row 1. But our value is the same as Salesforce's last_synced,\n"
        "so Salesforce already has it. We cross the note off and make no call.",
    )
    w.said(w.push(w.salesforce))
    w.show()

    w.title(
        "Push to NetSuite: send only what changed",
        "id_map gives NetSuite's id for row 1. Compared with NetSuite's last_synced, only the email is new.\n"
        "When it works: cross off the note, and save what NetSuite now has as its last_synced.",
    )
    w.said(w.push(w.netsuite))
    w.show()

    w.title(
        "Next round: the second echo check",
        "Our write changed the contact in NetSuite, so NetSuite's next pull sees it as 'changed'.\n"
        "It equals last_synced, so it is our own write coming back: 'unchanged'. The loop stops here.",
    )
    w.said(w.pull(w.salesforce))
    w.said(w.pull(w.netsuite))
    w.show()

    w.title(
        "Bob's phone is changed in two places at once",
        "A rep types one phone in Salesforce. The customer's own app writes another one in Postgres.\n"
        "Both differ from last_synced, so both sides changed it. Somebody has to win.",
    )
    w.sf.admin_user_edit(w.app_id("salesforce", bob), Phone="555-FROM-SF")
    edit_row(w.app, bob, phone="555-FROM-APP")
    w.show()

    w.title(
        "Pull from both apps: the owner rule decides",
        "The customer chose who owns each field: Salesforce owns names and email, Postgres owns the phone.\n"
        "So the phone from Postgres stays. The losing value is saved in conflicts, never thrown away.\n"
        "Look at Salesforce's last_synced: it is what Salesforce has now, not what we kept.",
    )
    for engine in (w.salesforce, w.netsuite):
        w.said(w.pull(engine))
    w.show()

    w.title(
        "Push to both apps: the winner goes out",
        "Salesforce's last_synced (555-FROM-SF) differs from our phone, so the push sends our phone.\n"
        "NetSuite never saw either edit, and gets the winner too.",
    )
    for engine in (w.salesforce, w.netsuite):
        w.said(w.push(engine))
    w.show()
    print(f"\n{bold('Done. All three places agree again, and nothing was lost.')}\n")


if __name__ == "__main__":
    main()

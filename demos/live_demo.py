"""Run: uv run demos/live_demo.py   then open http://127.0.0.1:8000
A page with buttons. Each button runs the real sync, records every step, and plays it back.

The page makes nothing up. Every step holds the API call that was made, the status that came back,
what pull() and push() returned, and what was in the three places and in our tables at that moment.
Only the trouble is made on purpose, and the waits are written down instead of waited."""

import json
import random
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from common import Clock

from stacksync_mini.connectors.netsuite import NetSuiteConnector
from stacksync_mini.connectors.salesforce import SalesforceConnector
from stacksync_mini.database import connect, reset_tables
from stacksync_mini.engine import SyncEngine, sync
from stacksync_mini.fakes.netsuite import FakeNetSuite
from stacksync_mini.fakes.salesforce import FakeSalesforce

PORT = 8000
NAMES = {"salesforce": "Salesforce", "postgres": "Postgres", "netsuite": "NetSuite"}
NETSUITE_FIELD = {"FirstName": "firstName", "LastName": "lastName", "Email": "email", "Phone": "phone"}
POSTGRES_FIELD = {"FirstName": "first_name", "LastName": "last_name", "Email": "email", "Phone": "phone"}


def contacts(n):
    return "1 contact" if n == 1 else f"{n} contacts"


class Simulation:
    """Three places, the real sync between them, and a recording of what happens."""

    def __init__(self, contacts_at_start):
        self.clock = clock = Clock()
        self.sf, self.ns = FakeSalesforce(clock=clock), FakeNetSuite(clock=clock)
        reset_tables("salesforce", "netsuite")
        self.app = connect()  # the customer's app
        self.engines = [
            SyncEngine(SalesforceConnector(self.sf, clock, sleep=self._wait)),
            SyncEngine(NetSuiteConnector(self.ns, clock, sleep=self._wait)),
        ]
        self.sf.admin_seed(contacts_at_start)
        self._sync_all()  # everyone starts with the same contacts. This part is not recorded
        self._sync_all()

        self.frames, self.seen, self.row_of = [], {place: {} for place in NAMES}, {}
        self.calls, self.edits, self.waited, self.seconds = {"salesforce": 0, "netsuite": 0}, 0, 0, 0
        self.trouble = lambda app, way: None  # a scenario can make calls fail
        for engine, fake in zip(self.engines, (self.sf, self.ns), strict=True):
            engine.connector.caller.request = self._recorded_call(engine.app, fake.request)
            engine.pull = self._recorded_step(
                f"Pull from {NAMES[engine.app]}", "read our bookmark", engine.pull
            )
            engine.push = self._recorded_step(f"Push to {NAMES[engine.app]}", "read our notes", engine.push)
        self.start = self._changes()

    # ---------- what people do ----------

    def edit(self, place, row, field, value):
        """Someone changes one field of one contact, in one of the three places."""
        self.edits += 1
        if place == "postgres":
            self.app.execute(f"UPDATE contacts SET {POSTGRES_FIELD[field]} = %s WHERE id = %s", (value, row))
            return
        app_id = self.app.execute(
            "SELECT app_id FROM id_map WHERE app = %s AND db_id = %s", (place, row)
        ).fetchone()[0]
        if place == "salesforce":
            self.sf.admin_user_edit(app_id, **{field: value})
        else:
            self.ns.admin_user_edit(app_id, **{NETSUITE_FIELD[field]: value})

    def add(self, n):
        """The customer's app adds new contacts to Postgres."""
        self.edits += n
        self.app.execute(
            "INSERT INTO contacts (first_name, last_name, email, phone) SELECT 'New', i::text,"
            " 'new' || i || '@example.com', '555-' || lpad(i::text, 4, '0')"
            " FROM generate_series(1, %s) i",
            (n,),
        )

    # ---------- the sync ----------

    def sync(self):
        """One real round of the sync. Only this is timed, without the time the recording takes."""
        self.recording_time = 0
        start = time.perf_counter()
        self._sync_all()
        self.seconds += time.perf_counter() - start - self.recording_time
        self._finish_last_step()

    def _sync_all(self):
        self.clock.now += 5
        sync(self.engines)
        self.clock.now += 5

    def sent(self, *apps):
        """How many contacts we sent so far, counted from the calls we made."""
        return sum(f["count"] for f in self.frames if f.get("way") == "write" and f["app"] in (apps or NAMES))

    # ---------- the recording ----------

    def say(self, text, **more):
        """Record one step: a line of text, what changed in the three places, and our tables."""
        self.frames.append({"text": text, "changes": self._changes(), "tables": self._tables(), **more})

    @contextmanager
    def _not_timed(self):
        start = time.perf_counter()
        yield
        self.recording_time += time.perf_counter() - start

    def _finish_last_step(self):
        """What we read from an app is saved in Postgres after the call. Show it in the same step."""
        for place, cells in self._changes().items():
            self.frames[-1]["changes"][place].update(cells)
        self.frames[-1]["tables"] = self._tables()

    def _wait(self, seconds):
        with self._not_timed():
            self.waited += seconds
            self.say(f"Wait {seconds:.1f} seconds, then try again", kind="wait")

    def _recorded_step(self, name, first, step):
        """pull() or push() of the engine, plus a record of what it returned."""

        def run():
            with self._not_timed():
                self._finish_last_step()
                self.say(f"{name}: {first}", kind="start")
            did = step()
            with self._not_timed():
                self._finish_last_step()
                counts = ", ".join(
                    f"{n} {what}" for what, n in did.items() if n and what not in ("api_calls", "stopped")
                )
                stopped = did["stopped"] != "caught up"
                news = [counts] if counts else [] if stopped else ["no news"]
                self.say(
                    f"{name}: " + ". ".join(news + ([f"stopped, {did['stopped']}"] if stopped else [])),
                    kind="step",
                    trouble=stopped,
                )
            return did

        return run

    def _recorded_call(self, app, request):
        """The app's own request function, plus the trouble we want, plus a record of the call."""

        def call(method, path, params=None, body=None, headers=None):
            with self._not_timed():
                self._finish_last_step()
            way = "read" if path.endswith(("/suiteql", "/queryAll")) or "/query/" in path else "write"
            trouble = self.trouble(app, way)
            answer = None
            if trouble in (None, "lost"):  # in these two cases the call reaches the app
                answer = request(method, path, params, body, headers)
                self.calls[app] += 1
            if trouble == "busy":
                answer = 429, {}, None
            with self._not_timed():
                self._record_call(app, way, trouble, method, path, body, answer)
            if trouble in ("lost", "down"):
                raise TimeoutError
            return answer

        return call

    def _record_call(self, app, way, trouble, method, path, body, answer):
        name = NAMES[app]
        if way == "read":
            found = answer[2] if answer and answer[2] else {}
            count = len(found.get("records", found.get("items", [])))
            text = f"Read {contacts(count)} from {name}"
        else:
            count = len(body["records"]) if body and "records" in body else 1
            text = f"Send {contacts(count)} to {name}"
        if trouble:
            text = {
                "lost": f"{name} saved {contacts(count)}, but its reply got lost",
                "busy": f"{name} says: too many calls at once",
                "down": f"{name} does not answer",
            }[trouble]
        status = "no reply" if trouble in ("lost", "down") else answer[0]
        self.say(
            text,
            kind="call",
            app=app,
            way=way,
            trouble=trouble,
            count=count,
            call=f"{method} {path}",
            status=status,
        )

    def _tables(self):
        """Our own tables, as they are right now."""

        def ask(query):
            return self.app.execute(query).fetchall()

        return {
            "notes": dict(ask("SELECT app, count(DISTINCT db_id) FROM changes GROUP BY app")),
            "bookmark": ask(
                "SELECT app, list, right(left(changed_at, 19), 8), app_id FROM bookmark"
                " ORDER BY app DESC, list"
            ),
            "conflicts": ask("SELECT db_id, field, kept, lost FROM conflicts ORDER BY ctid DESC LIMIT 3"),
            "conflict_count": ask("SELECT count(*) FROM conflicts")[0][0],
            "issues": ask("SELECT app, db_id, code, message FROM issues ORDER BY app DESC"),
        }

    def _look(self):
        """What each place holds right now, read straight from it, without API calls."""
        for app, app_id, row in self.app.execute(
            "SELECT app, app_id, db_id FROM id_map WHERE app_id IS NOT NULL"
        ):
            self.row_of[f"{app} {app_id}"] = str(row)
        return {
            "salesforce": {
                f"salesforce {i}": v
                for i, *v in self.sf.db.execute(
                    "SELECT Id, FirstName, LastName, Email, Phone FROM contact WHERE IsDeleted = 0"
                )
            },
            "postgres": {
                str(i): v
                for i, *v in self.app.execute(
                    "SELECT id, first_name, last_name, email, phone FROM contacts WHERE NOT deleted"
                )
            },
            "netsuite": {
                f"netsuite {i}": v
                for i, *v in self.ns.db.execute("SELECT id, firstname, lastname, email, phone FROM contact")
            },
        }

    def _changes(self):
        """Only what is different from the last time we looked."""
        now, before = self._look(), self.seen
        self.seen = now
        return {
            place: {key: values for key, values in now[place].items() if before[place].get(key) != values}
            for place in NAMES
        }

    def result(self):
        places = [sorted(map(str, place.values())) for place in self._look().values()]

        def rename(changes):  # an app's id -> our row number, so the page can line the places up
            return {
                place: {self.row_of.get(key, key): v for key, v in cells.items()}
                for place, cells in changes.items()
            }

        return {
            "start": rename(self.start),
            "frames": [{**frame, "changes": rename(frame["changes"])} for frame in self.frames],
            "result": {
                "match": places[0] == places[1] == places[2],
                "contacts": [len(p) for p in places],
                "edits": self.edits,
                "seconds": self.seconds,
                "calls": self.calls,
                "waited": self.waited,
                "conflicts": self.app.execute("SELECT count(*) FROM conflicts").fetchone()[0],
                "issues": self.app.execute("SELECT count(*) FROM issues").fetchone()[0],
            },
        }


# ---------- the buttons ----------


def three_people():
    s = Simulation(3)
    s.edit("salesforce", 1, "Email", "rep@example.com")
    s.say("A sales rep changes an email in Salesforce")
    s.edit("postgres", 2, "Phone", "555-APP")
    s.say("The customer's app changes a phone in Postgres")
    s.edit("netsuite", 3, "LastName", "Finance")
    s.say("Someone in finance changes a name in NetSuite")
    s.sync()
    s.say("Sync once more. Will our own changes go round in circles?")
    first_round = s.sent()
    s.sync()
    s.say(f"The second round sent {contacts(s.sent() - first_round)}")
    return s


def many_people():
    s = Simulation(500)
    for person in range(1, 501):
        place, field = random.choice(list(NAMES)), random.choice(["Email", "Phone"])
        value = f"person{person}@example.com" if field == "Email" else f"555-P{person}"
        s.edit(place, random.randint(1, 500), field, value)
        if person % 20 == 0:
            s.say(f"{person} people have changed a contact, in all three places")
    s.sync()
    return s


def same_contact():
    s = Simulation(3)
    s.edit("salesforce", 1, "Email", "sales@example.com")
    s.say("A sales rep changes the email of contact 1 in Salesforce")
    s.edit("netsuite", 1, "Email", "finance@example.com")
    s.say("At the same time, someone changes the same email in NetSuite")
    s.edit("postgres", 1, "Phone", "555-APP")
    s.say("And the customer's app changes the phone of contact 1")
    s.sync()
    for field, kept, lost in s.app.execute("SELECT field, kept, lost FROM conflicts").fetchall():
        s.say(f"Both changed the {field}. {kept} won, and {lost} is saved in conflicts")
    return s


def lost_reply():
    s = Simulation(0)
    s.add(3)
    s.say("The customer's app adds 3 new contacts")
    replies = iter(["lost"])
    s.trouble = lambda app, way: next(replies, None) if (app, way) == ("salesforce", "write") else None
    s.sync()
    s.say(
        f"We sent {contacts(s.sent('salesforce'))} to Salesforce in total."
        f" It has {len(s._look()['salesforce'])}, so no copies"
    )
    return s


def app_down():
    s = Simulation(4)
    s.trouble = lambda app, way: "down" if app == "netsuite" else None
    s.say("NetSuite goes down", kind="down", app="netsuite")
    for row in (1, 2):
        s.edit("salesforce", row, "Phone", f"555-REP{row}")
    s.edit("postgres", 3, "Phone", "555-APP3")
    s.say("People keep working in Salesforce and Postgres")
    s.sync()
    waiting = s.app.execute("SELECT count(DISTINCT db_id) FROM changes WHERE app = 'netsuite'").fetchone()[0]
    s.say(f"Waiting for NetSuite: {contacts(waiting)}")
    s.trouble = lambda app, way: None
    s.say("NetSuite is back", kind="up", app="netsuite")
    s.sync()
    return s


def too_busy():
    s = Simulation(4)
    for row in range(1, 5):
        s.edit("postgres", row, "Phone", f"555-APP{row}")
    s.say("The customer's app changes 4 phones")
    replies = iter([None, "busy", "busy"])
    s.trouble = lambda app, way: next(replies, None) if (app, way) == ("netsuite", "write") else None
    s.sync()
    return s


def bad_contact():
    s = Simulation(0)
    s.add(200)
    s.app.execute("UPDATE contacts SET email = 'no-at-sign' WHERE id = 77")
    s.say("The customer's app adds 200 contacts. One has a broken email")
    s.sync()
    refused = s.app.execute("SELECT count(DISTINCT db_id) FROM issues").fetchone()[0]
    s.say(
        f"Salesforce took {contacts(len(s._look()['salesforce']))}. In issues: {contacts(refused)}",
        kind="issue",
    )
    s.edit("postgres", 77, "Email", "fixed@example.com")
    s.say("A person fixes the email")
    s.sync()
    return s


SCENARIOS = {
    f.__name__: f
    for f in (three_people, many_people, same_contact, lost_reply, app_down, too_busy, bad_contact)
}


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            self._reply(
                200, "text/html; charset=utf-8", Path(__file__).with_name("live_demo.html").read_bytes()
            )
        else:
            self._reply(404, "text/plain", b"not found")

    def do_POST(self):
        # Only our own page may press the buttons. Without this, any website open in the browser could.
        if (
            self.headers["Host"] != f"127.0.0.1:{PORT}"
            or self.headers["Origin"] != f"http://127.0.0.1:{PORT}"
        ):
            return self._reply(403, "text/plain", b"not allowed")
        scenario = SCENARIOS.get(self.path.removeprefix("/run/"))
        if not scenario:
            return self._reply(404, "text/plain", b"not found")
        self._reply(200, "application/json", json.dumps(scenario().result()).encode())

    def _reply(self, status, kind, body):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    print(f"Open http://127.0.0.1:{PORT}   (Ctrl+C to stop)")
    HTTPServer(("127.0.0.1", PORT), Page).serve_forever()  # this laptop only, one run at a time

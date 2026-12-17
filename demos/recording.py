"""The real sync between three places, and a recording of every step, for the web pages.

Every step holds the API call that was made, the status that came back, what pull() and push()
returned, and what was in the three places and in our tables at that moment.
Only the trouble is made on purpose, and the waits are written down instead of waited."""

import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal, LiteralString

from common import Clock, edit_row, one_value

from stacksync_mini.calls import Reply
from stacksync_mini.connectors import Connector
from stacksync_mini.connectors.netsuite import NAMES as NETSUITE_FIELD
from stacksync_mini.connectors.netsuite import NetSuiteConnector
from stacksync_mini.connectors.salesforce import NAMES as SALESFORCE_FIELD
from stacksync_mini.connectors.salesforce import SalesforceConnector
from stacksync_mini.contact import FIELDS, Values
from stacksync_mini.database import connect, reset_tables
from stacksync_mini.engine import Report, SyncEngine, sync
from stacksync_mini.fakes.netsuite import FakeNetSuite
from stacksync_mini.fakes.salesforce import FakeSalesforce

NAMES = {"salesforce": "Salesforce", "postgres": "Postgres", "netsuite": "NetSuite"}

type Trouble = Literal["lost", "busy", "down"]
type Places = dict[str, dict[str, list[Any]]]  # place -> contact -> its values
type Steps = list[tuple[SyncEngine, Literal["pull", "push"], Report]]  # what sync() returns


@dataclass
class SyncRound:
    """One round of the sync: how long it took, and what each pull and push did."""

    seconds: float
    did: Steps


def contacts(n: int) -> str:
    return "1 contact" if n == 1 else f"{n} contacts"


class RecordedEngine(SyncEngine):
    """The real engine, plus a record of what each pull and push returned."""

    def __init__(self, connector: Connector, simulation: "Simulation") -> None:
        super().__init__(connector)
        self.simulation = simulation

    def pull(self) -> Report:
        return self.simulation.record_step(
            f"Pull from {NAMES[self.app]}", "find the last contact we read", super().pull
        )

    def push(self) -> Report:
        return self.simulation.record_step(f"Push to {NAMES[self.app]}", "read our notes", super().push)


class Simulation:
    """Three places, the real sync between them, and a recording of what happens."""

    def __init__(self, contacts_at_start: int, renamed: Sequence[Values] = ()) -> None:
        """renamed: what a person types over the first contacts in Salesforce, before the recording."""
        self.clock = clock = Clock()
        self.sf, self.ns = FakeSalesforce(clock=clock), FakeNetSuite(clock=clock)
        reset_tables("salesforce", "netsuite")
        self.app = connect()  # the customer's app
        salesforce = SalesforceConnector(self.sf, clock, sleep=self._wait)
        netsuite = NetSuiteConnector(self.ns, clock, sleep=self._wait)
        self.engines: list[SyncEngine] = [SyncEngine(salesforce), SyncEngine(netsuite)]
        self.sf.admin_seed(contacts_at_start)
        seeded = self.sf.db.execute("SELECT Id FROM contact ORDER BY Id").fetchall()
        for (record_id,), values in zip(seeded, renamed, strict=False):
            self.sf.admin_user_edit(
                record_id,
                **{SALESFORCE_FIELD[field]: value for field, value in zip(FIELDS, values, strict=True)},
            )
        self._sync_all()  # everyone starts with the same contacts. This part is not recorded
        self._sync_all()

        self.frames: list[dict[str, Any]] = []
        self.seen: Places = {place: {} for place in NAMES}
        self.row_of: dict[str, str] = {}
        self.calls = {"salesforce": 0, "netsuite": 0}
        self.edits = 0
        self.waited = self.seconds = self.recording_time = 0.0
        self.trouble: Callable[[str, str], Trouble | None] = lambda app, way: None  # a scenario can change it
        # From here on, every call and every step is recorded.
        salesforce.caller.request = self._recorded_call("salesforce", self.sf.request)
        netsuite.caller.request = self._recorded_call("netsuite", self.ns.request)
        self.engines = [RecordedEngine(salesforce, self), RecordedEngine(netsuite, self)]
        self.start = self._changes()

    # ---------- what people do ----------

    def edit(self, place: str, row: int, field: str, value: str | None) -> str | None:
        """Someone changes one field of one contact, in one of the three places. The field is one of FIELDS.
        Returns the reason when the place says no, as NetSuite does to an email without "@"."""
        if place == "postgres":
            edit_row(self.app, row, **{field: value})
        else:
            app_id = one_value(
                self.app.execute("SELECT app_id FROM id_map WHERE app = %s AND db_id = %s", (place, row))
            )
            if place == "salesforce":
                self.sf.admin_user_edit(app_id, **{SALESFORCE_FIELD[field]: value})
            else:
                status, _, answer = self.ns.admin_user_edit(app_id, **{NETSUITE_FIELD[field]: value})
                if status != 204:
                    detail: str = answer["o:errorDetails"][0]["detail"]
                    return detail
        self.edits += 1
        return None

    def add(self, n: int) -> None:
        """The customer's app adds new contacts to Postgres."""
        self.edits += n
        self.app.execute(
            "INSERT INTO contacts (first_name, last_name, email, phone) SELECT 'New', i::text,"
            " 'new' || i || '@example.com', '555-' || lpad(i::text, 4, '0')"
            " FROM generate_series(1, %s) i",
            (n,),
        )

    # ---------- the sync ----------

    def sync(self) -> SyncRound:
        """One real round of the sync. Only this is timed, without the time the recording takes."""
        self.recording_time = 0.0
        start = time.perf_counter()
        did = self._sync_all()
        seconds = time.perf_counter() - start - self.recording_time
        self.seconds += seconds
        self._finish_last_step()
        return SyncRound(seconds, did)

    def _sync_all(self) -> Steps:
        self.clock.now += 5
        did = sync(self.engines)
        self.clock.now += 5
        return did

    def sent(self, *apps: str) -> int:
        """How many contacts we sent so far, counted from the calls we made."""
        return sum(f["count"] for f in self.frames if f.get("way") == "write" and f["app"] in (apps or NAMES))

    # ---------- the recording ----------

    def say(self, text: str, **more: Any) -> None:
        """Record one step: a line of text, a picture of the three places and our tables, and more."""
        self.frames.append({"text": text, **self.picture(), **more})

    def picture(self) -> dict[str, Any]:
        """What a step shows of the three places and our tables: only what changed since the last step."""
        return {"changes": self._changes(), "tables": self._tables()}

    def update_picture(self, step: dict[str, Any]) -> None:
        """Bring the picture of a step up to date with what happened since it was taken."""
        for place, cells in self._changes().items():
            step["changes"][place].update(cells)
        step["tables"] = self._tables()

    @contextmanager
    def _not_timed(self) -> Iterator[None]:
        start = time.perf_counter()
        yield
        self.recording_time += time.perf_counter() - start

    def _finish_last_step(self) -> None:
        """What we read from an app is saved in Postgres after the call. Show it in the same step."""
        if self.frames:  # the first step of a recording has no step before it
            self.update_picture(self.frames[-1])

    def _wait(self, seconds: float) -> None:
        with self._not_timed():
            self.waited += seconds
            self.say(f"Wait {seconds:.1f} seconds, then try again", kind="wait")

    def record_step(self, name: str, first: str, step: Callable[[], Report]) -> Report:
        """Run one pull or push of the engine, and record what it returned."""
        with self._not_timed():
            self._finish_last_step()
            self.say(f"{name}: {first}", kind="start")
        did = step()
        with self._not_timed():
            self._finish_last_step()
            counts = [f"{n} {what}" for what, n in did.items() if n and what not in ("api_calls", "stopped")]
            stopped = did["stopped"] != "caught up"
            news = [", ".join(counts)] if counts else [] if stopped else ["no news"]
            if stopped:
                news.append(f"stopped, {did['stopped']}")
            self.say(f"{name}: {'. '.join(news)}", kind="step", trouble=stopped)
        return did

    def _recorded_call(self, app: str, request: Callable[..., Reply]) -> Callable[..., Reply]:
        """The app's own request function, plus the trouble we want, plus a record of the call."""

        def call(
            method: str,
            path: str,
            params: dict[str, Any] | None = None,
            body: dict[str, Any] | None = None,
            headers: dict[str, str] | None = None,
        ) -> Reply:
            with self._not_timed():
                self._finish_last_step()
            way = "read" if path.endswith(("/suiteql", "/queryAll")) or "/query/" in path else "write"
            trouble = self.trouble(app, way)
            answer: Reply | None = None
            if trouble in (None, "lost"):  # in these two cases the call reaches the app
                answer = request(method, path, params, body, headers)
                self.calls[app] += 1
            if trouble == "busy":
                answer = 429, {}, None
            with self._not_timed():
                self._record_call(app, way, trouble, method, path, body, answer)
            if answer is None or trouble == "lost":
                raise TimeoutError
            return answer

        return call

    def _record_call(
        self,
        app: str,
        way: str,
        trouble: Trouble | None,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        answer: Reply | None,
    ) -> None:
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
        status = "no reply" if answer is None or trouble == "lost" else answer[0]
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

    def _tables(self) -> dict[str, Any]:
        """Our own tables, as they are right now."""

        def ask(query: LiteralString) -> list[Any]:
            return self.app.execute(query).fetchall()

        return {
            "notes": dict(ask("SELECT app, count(DISTINCT db_id) FROM changes GROUP BY app")),
            "last_read": ask(
                "SELECT app, list, right(left(changed_at, 19), 8), app_id FROM last_read"
                " ORDER BY app DESC, list"
            ),
            "conflicts": ask("SELECT db_id, field, kept, lost FROM conflicts ORDER BY ctid DESC LIMIT 3"),
            "conflict_count": ask("SELECT count(*) FROM conflicts")[0][0],
            "issues": ask("SELECT app, db_id, code, message FROM issues ORDER BY app DESC"),
        }

    def _look(self) -> Places:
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

    def _changes(self) -> Places:
        """Only what is different from the last time we looked."""
        now, before = self._look(), self.seen
        self.seen = now
        return {
            place: {key: values for key, values in now[place].items() if before[place].get(key) != values}
            for place in NAMES
        }

    def close(self) -> None:
        """Let go of the three places and our database connections."""
        self.sf.db.close()
        self.ns.db.close()
        self.app.close()
        for engine in self.engines:
            engine.db.close()

    def result(self) -> dict[str, Any]:
        places = [sorted(map(str, place.values())) for place in self._look().values()]

        def rename(changes: Places) -> Places:
            """Swap each app's id for our row number, so the page can line the places up."""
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
                "conflicts": one_value(self.app.execute("SELECT count(*) FROM conflicts")),
                "issues": one_value(self.app.execute("SELECT count(*) FROM issues")),
            },
        }

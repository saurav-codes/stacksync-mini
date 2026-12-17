"""Run: uv run demos/hands_on.py   then open http://127.0.0.1:8000 (or http://localhost:8000)
A page that shows Salesforce, Postgres and NetSuite side by side. Change a cell in one of them,
and watch the sync carry it to the other two.

The sync runs by itself in the background, again and again, like Stacksync: once a second while
there is news, and once every five seconds when it is quiet. An edit only changes that one place.
The worker finds it on its next check, with the real engine and real API calls to the fakes.

The page makes nothing up. Every round holds the API calls that were made, what pull() and push()
returned, and what was in the three places and in our tables after each step."""

import json
import queue
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from common import PORT, LocalPage
from recording import NAMES, Simulation

from stacksync_mini.contact import FIELDS, Values
from stacksync_mini.timer import FAST_SECONDS, seconds_to_wait, was_quiet

PEOPLE: list[Values] = [
    ["Ada", "Lovelace", "ada@example.com", "555-0101"],
    ["Grace", "Hopper", "grace@example.com", "555-0102"],
    ["Alan", "Turing", "alan@example.com", "555-0103"],
    ["Edith", "Clarke", "edith@example.com", "555-0104"],
    ["Katherine", "Johnson", "katherine@example.com", "555-0105"],
    ["Linus", "Torvalds", "linus@example.com", "555-0106"],
]
ROUNDS_KEPT = 200
STEP_KEYS = ("kind", "text", "place", "row", "field", "app", "way", "call", "status", "trouble", "state")


class BadBody(Exception):
    """The request asks for something we can't do. The message says why, in plain words."""


@dataclass
class Edit:
    """A person changes one field of one contact, in one place."""

    place: str
    row: int
    field: str
    value: str | None


class Workspace(Simulation):
    """Six people in all three places, the real sync, and a record of the last rounds it ran."""

    def __init__(self) -> None:
        super().__init__(len(PEOPLE), renamed=PEOPLE)
        self.running = True
        self.next_round_at = time.monotonic()
        self.rounds_run = 0
        self.quiet_rounds = 0
        self.rounds: deque[dict[str, Any]] = deque(maxlen=ROUNDS_KEPT)

    # ---------- what the page asks for ----------

    def edit_by_hand(self, edit: Edit) -> dict[str, Any]:
        """Make the edit in that place's own screen. No API call, no sync: the worker finds it."""
        contact = self._contact(edit.place, edit.row)
        who = " ".join(value for value in contact["values"][:2] if value) or f"row {edit.row}"
        refused = self.edit(edit.place, edit.row, edit.field, edit.value)
        if refused:
            return {"refused": f"{NAMES[edit.place]} said no: {refused}", "step": None, "state": self.state()}
        self.frames = []
        self.say(
            f"You changed the {edit.field.replace('_', ' ')} of {who} in {NAMES[edit.place]}",
            kind="edit",
            place=edit.place,
            row=edit.row,
            field=edit.field,
        )
        self.quiet_rounds = 0
        self.next_round_at = min(self.next_round_at, time.monotonic() + FAST_SECONDS)
        return {"refused": None, "step": to_step(self.frames[0]), "state": self.state()}

    def turn(self, running: bool) -> dict[str, Any]:
        """Pause the sync, or start it again. Starting it checks at once."""
        self.running = running
        self.next_round_at = time.monotonic()
        return self.state()

    def rounds_after(self, number: int) -> dict[str, Any]:
        return {"rounds": [r for r in self.rounds if r["number"] > number], "state": self.state()}

    def state(self) -> dict[str, Any]:
        """Everything the page shows, read from the three places and our tables right now."""
        places = self._look()
        rows: dict[int, dict[str, Any]] = {
            int(row): {"row": int(row)} | dict.fromkeys(NAMES) for row in sorted(places["postgres"], key=int)
        }
        for place, held in places.items():
            for key, values in held.items():
                row = key if place == "postgres" else self.row_of.get(key)
                if row is not None and int(row) in rows:
                    rows[int(row)][place] = {"id": key.removeprefix(f"{place} "), "values": values}
        waiting = self.app.execute("SELECT app, count(DISTINCT db_id) FROM changes GROUP BY app").fetchall()
        conflicts = self.app.execute(
            "SELECT db_id, field, app, winner, kept, lost FROM conflicts ORDER BY ctid DESC"
        ).fetchall()
        issues = self.app.execute(
            "SELECT app, db_id, code, message FROM issues ORDER BY app, db_id"
        ).fetchall()
        return {
            "running": self.running,
            "contacts": list(rows.values()),
            "waiting": {"salesforce": 0, "netsuite": 0} | dict(waiting),
            "calls": dict(self.calls),
            "conflicts": [
                {"row": row, "field": name, "app": app, "winner": winner, "kept": kept, "lost": lost}
                for row, name, app, winner, kept, lost in conflicts
            ],
            "issues": [
                {"app": app, "row": row, "code": code, "message": message}
                for app, row, code, message in issues
            ],
            "worker": {
                "running": self.running,
                "check_every": seconds_to_wait(self.quiet_rounds),
                "next_check_in": self.seconds_to_next_round(),
                "rounds": self.rounds_run,
                "quiet_rounds": self.quiet_rounds,
            },
        }

    # ---------- what the worker does ----------

    def seconds_to_next_round(self) -> float | None:
        """None while the sync is paused."""
        return round(max(0.0, self.next_round_at - time.monotonic()), 2) if self.running else None

    def run_round(self) -> None:
        """One real round of the sync, recorded. A quiet round keeps its numbers, but not its steps."""
        self.rounds_run += 1
        self.next_round_at = time.monotonic()  # while it runs, the next check is "now"
        calls_before = sum(self.calls.values())
        self.frames = []
        done = self.sync()
        news = not was_quiet(done.did)
        self.quiet_rounds = 0 if news else self.quiet_rounds + 1
        self.rounds.append(
            {
                "number": self.rounds_run,
                "news": news,
                "seconds": done.seconds,
                "calls": sum(self.calls.values()) - calls_before,
                "steps": [to_step(frame) for frame in self.frames] if news else [],
            }
        )
        self.next_round_at = time.monotonic() + seconds_to_wait(self.quiet_rounds)

    # ---------- helpers ----------

    def picture(self) -> dict[str, Any]:
        return {"state": self.state()}

    def update_picture(self, step: dict[str, Any]) -> None:
        step["state"] = self.state()

    def _contact(self, place: str, row: int) -> dict[str, Any]:
        """What that place holds for that row. A row the place does not hold is a bad request."""
        for contact in self.state()["contacts"]:
            if contact["row"] == row and contact[place]:
                found: dict[str, Any] = contact[place]
                return found
        raise BadBody(f"{NAMES[place]} has no contact in row {row}")


def to_step(frame: dict[str, Any]) -> dict[str, Any]:
    """A recorded step, with the same keys every time."""
    return {**{key: frame.get(key) for key in STEP_KEYS}, "trouble": bool(frame.get("trouble"))}


@dataclass
class Job[T]:
    """Something a web request needs done on the worker thread, and the place for its answer."""

    do: Callable[["Workspace"], T]
    answer: queue.Queue[T | Exception] = field(default_factory=queue.Queue)


class Worker(threading.Thread):
    """The one thread that owns the workspace. The fakes and database connections belong to the thread
    that made them, so everything happens here: the rounds, and every request in between them."""

    def __init__(self) -> None:
        super().__init__(name="sync worker")
        self.inbox: queue.Queue[Job[Any] | None] = queue.Queue()  # None means stop

    def ask[T](self, do: Callable[[Workspace], T]) -> T:
        """Run this on the worker thread, and wait for the answer."""
        job = Job(do)
        self.inbox.put(job)
        answer = job.answer.get()
        if isinstance(answer, Exception):
            raise answer
        return answer

    def start_fresh(self) -> dict[str, Any]:
        return self.ask(self._replace_workspace)

    def stop(self) -> None:
        """Finish the round in progress, then end the thread."""
        self.inbox.put(None)
        self.join()

    def run(self) -> None:
        self.workspace = Workspace()
        while True:
            try:
                # Wait for the next round, but do any request that comes in at once.
                job = self.inbox.get(timeout=self.workspace.seconds_to_next_round())
            except queue.Empty:
                self.workspace.run_round()
                continue
            if job is None:
                break
            try:
                job.answer.put(job.do(self.workspace))
            except Exception as problem:  # the web request that asked shows it, and the worker goes on
                job.answer.put(problem)
        self.workspace.close()

    def _replace_workspace(self, old: Workspace) -> dict[str, Any]:
        old.close()
        self.workspace = Workspace()
        return self.workspace.state()


def read_edit(body: Any) -> Edit:
    if not isinstance(body, dict):
        raise BadBody("Send a JSON object")
    place, row, name, value = (body.get(key) for key in ("place", "row", "field", "value"))
    if place not in NAMES:
        raise BadBody(f"place must be one of {', '.join(NAMES)}")
    if not isinstance(row, int) or isinstance(row, bool):
        raise BadBody("row must be a whole number")
    if name not in FIELDS:
        raise BadBody(f"field must be one of {', '.join(FIELDS)}")
    if not isinstance(value, str):
        raise BadBody("value must be text")
    return Edit(place, row, name, value or None)  # an empty cell is an empty field


def read_running(body: Any) -> bool:
    if not isinstance(body, dict) or not isinstance(body.get("running"), bool):
        raise BadBody('Send {"running": true} or {"running": false}')
    running: bool = body["running"]
    return running


def read_after(query: str) -> int:
    after = parse_qs(query).get("after", ["0"])[0]
    if not after.isdigit():
        raise BadBody("after must be a whole number")
    return int(after)


class Page(LocalPage):
    worker: Worker

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        try:
            if url.path == "/":
                page = Path(__file__).with_name("hands_on.html").read_bytes()
                return self.reply(200, "text/html; charset=utf-8", page)
            if url.path == "/state":
                return self._answer(self.worker.ask(Workspace.state))
            if url.path == "/rounds":
                after = read_after(url.query)
                return self._answer(self.worker.ask(lambda workspace: workspace.rounds_after(after)))
        except BadBody as reason:
            return self.reply(400, "text/plain; charset=utf-8", str(reason).encode())
        self.reply(404, "text/plain", b"not found")

    def do_POST(self) -> None:
        if not self.from_our_page():
            return self.reply(403, "text/plain", b"not allowed")
        try:
            if self.path == "/edit":
                edit = read_edit(self._read_body())
                return self._answer(self.worker.ask(lambda workspace: workspace.edit_by_hand(edit)))
            if self.path == "/running":
                running = read_running(self._read_body())
                return self._answer(self.worker.ask(lambda workspace: workspace.turn(running)))
            if self.path == "/reset":
                return self._answer(self.worker.start_fresh())
        except BadBody as reason:
            return self.reply(400, "text/plain; charset=utf-8", str(reason).encode())
        self.reply(404, "text/plain", b"not found")

    def _read_body(self) -> Any:
        text = self.rfile.read(int(self.headers["Content-Length"] or 0))
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            raise BadBody("The body is not JSON") from None

    def _answer(self, answer: dict[str, Any]) -> None:
        self.reply(200, "application/json", json.dumps(answer).encode())


if __name__ == "__main__":
    Page.worker = worker = Worker()
    worker.start()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Page)  # this laptop only
    print(f"Open http://127.0.0.1:{PORT}   (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass  # Ctrl+C is how you stop it
    finally:
        server.server_close()
        worker.stop()

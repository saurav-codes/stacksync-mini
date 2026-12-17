"""Run: uv run demos/live_demo.py   then open http://127.0.0.1:8000 (or http://localhost:8000)
A page with buttons. Each button runs the real sync, records every step, and plays it back.

The page makes nothing up. Every step holds the API call that was made, the status that came back,
what pull() and push() returned, and what was in the three places and in our tables at that moment.
Only the trouble is made on purpose, and the waits are written down instead of waited."""

import json
import random
from http.server import HTTPServer
from pathlib import Path

from common import PORT, LocalPage, one_value
from recording import NAMES, Simulation, Trouble, contacts

# ---------- the buttons ----------


def three_people() -> Simulation:
    s = Simulation(3)
    s.edit("salesforce", 1, "email", "rep@example.com")
    s.say("A sales rep changes an email in Salesforce")
    s.edit("postgres", 2, "phone", "555-APP")
    s.say("The customer's app changes a phone in Postgres")
    s.edit("netsuite", 3, "last_name", "Finance")
    s.say("Someone in finance changes a name in NetSuite")
    s.sync()
    s.say("Sync once more. Will our own changes go round in circles?")
    first_round = s.sent()
    s.sync()
    s.say(f"The second round sent {contacts(s.sent() - first_round)}")
    return s


def many_people() -> Simulation:
    s = Simulation(500)
    for person in range(1, 501):
        place, field = random.choice(list(NAMES)), random.choice(["email", "phone"])
        value = f"person{person}@example.com" if field == "email" else f"555-P{person}"
        s.edit(place, random.randint(1, 500), field, value)
        if person % 20 == 0:
            s.say(f"{person} people have changed a contact, in all three places")
    s.sync()
    return s


def same_contact() -> Simulation:
    s = Simulation(3)
    s.edit("salesforce", 1, "email", "sales@example.com")
    s.say("A sales rep changes the email of contact 1 in Salesforce")
    s.edit("netsuite", 1, "email", "finance@example.com")
    s.say("At the same time, someone changes the same email in NetSuite")
    s.edit("postgres", 1, "phone", "555-APP")
    s.say("And the customer's app changes the phone of contact 1")
    s.sync()
    for field, kept, lost in s.app.execute("SELECT field, kept, lost FROM conflicts").fetchall():
        s.say(f"Both changed the {field}. {kept} won, and {lost} is saved in conflicts")
    return s


def lost_reply() -> Simulation:
    s = Simulation(0)
    s.add(3)
    s.say("The customer's app adds 3 new contacts")
    lost: list[Trouble] = ["lost"]
    s.trouble = lambda app, way: lost.pop() if lost and (app, way) == ("salesforce", "write") else None
    s.sync()
    s.say(
        f"We sent {contacts(s.sent('salesforce'))} to Salesforce in total."
        f" It has {len(s._look()['salesforce'])}, so no copies"
    )
    return s


def app_down() -> Simulation:
    s = Simulation(4)
    s.trouble = lambda app, way: "down" if app == "netsuite" else None
    s.say("NetSuite goes down", kind="down", app="netsuite")
    for row in (1, 2):
        s.edit("salesforce", row, "phone", f"555-REP{row}")
    s.edit("postgres", 3, "phone", "555-APP3")
    s.say("People keep working in Salesforce and Postgres")
    s.sync()
    waiting = one_value(s.app.execute("SELECT count(DISTINCT db_id) FROM changes WHERE app = 'netsuite'"))
    s.say(f"Waiting for NetSuite: {contacts(waiting)}")
    s.trouble = lambda app, way: None
    s.say("NetSuite is back", kind="up", app="netsuite")
    s.sync()
    return s


def too_busy() -> Simulation:
    s = Simulation(4)
    for row in range(1, 5):
        s.edit("postgres", row, "phone", f"555-APP{row}")
    s.say("The customer's app changes 4 phones")
    answers: list[Trouble | None] = [None, "busy", "busy"]
    s.trouble = lambda app, way: answers.pop(0) if answers and (app, way) == ("netsuite", "write") else None
    s.sync()
    return s


def bad_contact() -> Simulation:
    s = Simulation(0)
    s.add(200)
    s.app.execute("UPDATE contacts SET email = 'no-at-sign' WHERE id = 77")
    s.say("The customer's app adds 200 contacts. One has a broken email")
    s.sync()
    refused = one_value(s.app.execute("SELECT count(DISTINCT db_id) FROM issues"))
    s.say(
        f"Salesforce took {contacts(len(s._look()['salesforce']))}. In issues: {contacts(refused)}",
        kind="issue",
    )
    s.edit("postgres", 77, "email", "fixed@example.com")
    s.say("A person fixes the email")
    s.sync()
    return s


SCENARIOS = {
    f.__name__: f
    for f in (three_people, many_people, same_contact, lost_reply, app_down, too_busy, bad_contact)
}


class Page(LocalPage):
    def do_GET(self) -> None:
        if self.path == "/":
            self.reply(
                200, "text/html; charset=utf-8", Path(__file__).with_name("live_demo.html").read_bytes()
            )
        else:
            self.reply(404, "text/plain", b"not found")

    def do_POST(self) -> None:
        if not self.from_our_page():
            return self.reply(403, "text/plain", b"not allowed")
        scenario = SCENARIOS.get(self.path.removeprefix("/run/"))
        if not scenario:
            return self.reply(404, "text/plain", b"not found")
        self.reply(200, "application/json", json.dumps(scenario().result()).encode())


if __name__ == "__main__":
    print(f"Open http://127.0.0.1:{PORT}   (Ctrl+C to stop)")
    HTTPServer(("127.0.0.1", PORT), Page).serve_forever()  # this laptop only, one run at a time

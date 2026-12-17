"""The rules that keep one app and Postgres the same.

  pull()   app -> Postgres   read what changed in the app, and save it here
  push()   Postgres -> app   read our notes, and send what changed here
  sync()   pull from every app, then push to every app

The main idea is "last_synced": the values the app had the last time we read it or wrote to it.
If a side still has those values, that side has no news. That tells us who changed what, and it
stops a change from going round in circles.

In the code: "theirs" is the app's values, "ours" is the Postgres values.
"""

import uuid
from typing import Any, Literal

from psycopg.types.json import Jsonb

from stacksync_mini.calls import TryLater
from stacksync_mini.connectors import Connector
from stacksync_mini.contact import (
    FIELDS,
    Answer,
    AppContact,
    Busy,
    Change,
    Kind,
    LastRead,
    Refused,
    Saved,
    Values,
)
from stacksync_mini.database import connect

# Who wins when both sides changed the same field. The customer chooses this.
OWNER = {"first_name": "salesforce", "last_name": "salesforce", "email": "salesforce", "phone": "database"}
BUSY_TRIES = 4
CAUGHT_UP = "caught up"

type Pair = tuple[int, Values]  # our row id, and the last synced values
type Report = dict[str, Any]  # what one pull or push did


def sync(engines: list["SyncEngine"]) -> list[tuple["SyncEngine", Literal["pull", "push"], Report]]:
    """One round for all apps. Returns what each step did."""
    steps: list[tuple[SyncEngine, Literal["pull", "push"], Report]] = []
    for engine in engines:
        steps.append((engine, "pull", engine.pull()))
    # If a pull stopped early, we have not read all the news. A push could write over it.
    ready = [engine for engine, _, report in steps if report["stopped"] == CAUGHT_UP]
    for engine in ready:
        steps.append((engine, "push", engine.push()))
    return steps


def clean(values: Values) -> Values:
    """Salesforce cuts spaces at the ends, so we do too. Then "Bob " and "Bob" are the same."""
    return [(value or "").strip() or None for value in values]


class SyncEngine:
    def __init__(self, connector: Connector) -> None:
        self.connector = connector
        self.app = connector.name
        self.db = connect()

    # ---------- pull: app -> Postgres ----------

    def pull(self) -> Report:
        report: Report = {"created": 0, "updated": 0, "deleted": 0, "unchanged": 0}
        calls_before = self.connector.caller.count
        stopped = CAUGHT_UP
        try:
            for list_name in self.connector.lists:
                self._pull_list(list_name, report)
        except TryLater as reason:
            stopped = str(reason)  # the last contact we read is saved, so the next pull goes on from there
        return {**report, "api_calls": self.connector.caller.count - calls_before, "stopped": stopped}

    def _pull_list(self, list_name: str, report: Report) -> None:
        for page in self.connector.changes_after(list_name, self._find_last_read(list_name)):
            with self.db.transaction():  # save the contacts and the last read together, or not at all
                for contact in page:
                    report[self._save_contact(contact)] += 1
                if page:
                    self._save_last_read(list_name, page[-1].last_read)

    def _save_contact(self, contact: AppContact) -> str:
        """Save one contact from the app. Returns what happened."""
        theirs = clean(contact.values)
        pair = self._find_pair(contact.app_id) or self._find_lost_create(contact)

        if contact.deleted:
            return self._mark_deleted(pair)
        if not pair:
            return self._add_row(contact.app_id, theirs)
        db_id, last_synced = pair
        if theirs == last_synced:
            return "unchanged"  # no news, or our own push coming back
        return self._merge_row(contact.app_id, db_id, last_synced, theirs)

    def _mark_deleted(self, pair: Pair | None) -> str:
        if not pair:
            return "unchanged"  # we never had it, or we deleted it ourselves
        db_id, _ = pair
        # Mark the row, don't remove it. Losing customer data by mistake is worse.
        self.db.execute("UPDATE contacts SET deleted = true WHERE id = %s", (db_id,))
        # This app has nothing left to hear about the row.
        self._forget_pair(db_id)
        self.db.execute("DELETE FROM changes WHERE app = %s AND db_id = %s", (self.app, db_id))
        return "deleted"

    def _add_row(self, app_id: str, theirs: Values) -> str:
        row = self.db.execute(
            "INSERT INTO contacts (first_name, last_name, email, phone) VALUES (%s, %s, %s, %s) RETURNING id",
            theirs,
        ).fetchone()
        assert row
        self._save_pair(app_id, row[0], theirs)
        return "created"

    def _merge_row(self, app_id: str, db_id: int, last_synced: Values, theirs: Values) -> str:
        # FOR UPDATE locks the row until we save, so nobody can change it while we decide.
        row = self.db.execute(
            "SELECT first_name, last_name, email, phone FROM contacts WHERE id = %s FOR UPDATE", (db_id,)
        ).fetchone()
        if not row:
            return "unchanged"  # the row was deleted here. The next push deletes it in the app
        merged = [
            self._pick_value(db_id, *values)
            for values in zip(FIELDS, last_synced, clean(list(row)), theirs, strict=True)
        ]
        self.db.execute(
            "UPDATE contacts SET first_name = %s, last_name = %s, email = %s, phone = %s WHERE id = %s",
            [*merged, db_id],
        )
        # Save what the app has, not what we merged. If we kept a value of ours, it is still
        # different from the app's, so the next push sends it.
        self._save_pair(app_id, db_id, theirs)
        return "updated"

    def _pick_value(
        self, db_id: int, field: str, last_synced: str | None, ours: str | None, theirs: str | None
    ) -> str | None:
        """Choose the value for one field."""
        if ours in (last_synced, theirs):
            return theirs  # only the app changed it, or both sides agree
        if theirs == last_synced:
            return ours  # only Postgres changed it
        # Both changed it. The owner wins, and we keep a record of the value that lost.
        if OWNER[field] == self.app:
            winner, kept, lost = self.app, theirs, ours
        else:
            winner, kept, lost = "database", ours, theirs
        self.db.execute(
            "INSERT INTO conflicts (app, db_id, field, winner, kept, lost) VALUES (%s, %s, %s, %s, %s, %s)",
            (self.app, db_id, field, winner, kept, lost),
        )
        return kept

    # ---------- push: Postgres -> app ----------

    def push(self) -> Report:
        report: Report = {"created": 0, "updated": 0, "deleted": 0, "busy": 0, "issues": 0}
        calls_before = self.connector.caller.count
        to_send: dict[Kind, list[Change]] = {"created": [], "updated": [], "deleted": []}
        for change in self._read_changes():
            kind = self._what_to_send(change)
            if kind:
                to_send[kind].append(change)
            else:
                self._cross_off(change)

        stopped = CAUGHT_UP
        try:
            for kind, changes in to_send.items():
                for start in range(0, len(changes), self.connector.batch):
                    if not self._send(kind, changes[start : start + self.connector.batch], report):
                        stopped = "some rows are still busy and wait for the next push"
        except TryLater as reason:
            stopped = str(reason)  # we still have the notes, so the next push sends the rest
        return {**report, "api_calls": self.connector.caller.count - calls_before, "stopped": stopped}

    def _read_changes(self) -> list[Change]:
        """The rows we have notes about. Five edits to one row are five notes, but one row here."""
        rows = self.db.execute(
            """
            SELECT note.db_id, note.ids, c.id IS NULL OR c.deleted,
                   pair.app_id, pair.last_synced, pair.create_key,
                   c.first_name, c.last_name, c.email, c.phone
            FROM (SELECT db_id, array_agg(id) AS ids FROM changes WHERE app = %s GROUP BY db_id) note
            LEFT JOIN contacts c ON c.id = note.db_id
            LEFT JOIN id_map pair ON pair.db_id = note.db_id AND pair.app = %s
            ORDER BY note.db_id
            """,
            (self.app, self.app),
        ).fetchall()
        return [
            Change(
                db_id=db_id,
                note_ids=note_ids,
                ours=clean(ours),
                deleted=deleted,
                app_id=app_id,
                last_synced=last_synced,
                create_key=create_key or str(uuid.uuid4()),  # if we sent this row before, use the same key
            )
            for db_id, note_ids, deleted, app_id, last_synced, create_key, *ours in rows
        ]

    def _what_to_send(self, change: Change) -> Kind | None:
        app_has_it = change.app_id is not None
        if change.deleted:
            return "deleted" if app_has_it else None
        values = dict(zip(FIELDS, change.ours, strict=True))
        if not app_has_it:
            change.to_write = values
            return "created"
        # Only the fields we changed, so we don't write old values over the others.
        before = dict(zip(FIELDS, change.last_synced or [], strict=True))
        change.to_write = {field: value for field, value in values.items() if value != before[field]}
        return "updated" if change.to_write else None

    def _send(self, kind: Kind, changes: list[Change], report: Report) -> bool:
        """Send one batch. Contacts that are busy get a few more tries. False: some are still busy."""
        if kind == "created":
            self._remember_create(changes)
        for attempt in range(BUSY_TRIES):
            answers = self.connector.write(kind, changes)
            with self.db.transaction():
                for change, answer in zip(changes, answers, strict=True):
                    report[self._save_answer(kind, change, answer)] += 1
            changes = [c for c, answer in zip(changes, answers, strict=True) if isinstance(answer, Busy)]
            if not changes:
                return True
            self.connector.caller.wait(attempt)
        return False

    def _save_answer(self, kind: Kind, change: Change, answer: Answer) -> str:
        """Save what the app said about one contact. Returns what happened."""
        match answer:
            case Busy():
                return "busy"  # keep the note, so we can't forget this row
            case Refused(code, message):
                # Trying again won't fix bad data. When a person fixes the row, Postgres writes a new note.
                self._cross_off(change)
                self.db.execute(
                    "INSERT INTO issues (app, db_id, refused, code, message) VALUES (%s, %s, %s, %s, %s)",
                    (self.app, change.db_id, Jsonb(change.ours), code, message),
                )
                return "issues"
            case Saved(app_id):
                self._cross_off(change)
                if kind == "deleted":
                    self._forget_pair(change.db_id)
                else:
                    assert app_id
                    self._save_pair(app_id, change.db_id, change.ours)
                return kind

    def _cross_off(self, change: Change) -> None:
        """Done with this row. Delete the notes we read. A newer edit has a newer note, and it stays."""
        self.db.execute("DELETE FROM changes WHERE id = ANY(%s)", (change.note_ids,))
        self.db.execute("DELETE FROM issues WHERE app = %s AND db_id = %s", (self.app, change.db_id))

    # ---------- when the reply to a create gets lost ----------

    def _remember_create(self, changes: list[Change]) -> None:
        """Before we send new contacts, write down what we send. If the reply gets lost, we still know."""
        self.db.cursor().executemany(
            "INSERT INTO id_map (app, db_id, last_synced, create_key) VALUES (%s, %s, %s, %s)"
            " ON CONFLICT DO NOTHING",
            [(self.app, change.db_id, Jsonb(change.ours), change.create_key) for change in changes],
        )

    def _find_lost_create(self, contact: AppContact) -> Pair | None:
        """Is this a contact we created, but never got the reply for? Then connect it to its row."""
        pair: Pair | None = self.db.execute(
            "UPDATE id_map SET app_id = %s WHERE app = %s AND create_key = %s AND app_id IS NULL"
            " RETURNING db_id, last_synced",
            (contact.app_id, self.app, contact.create_key),
        ).fetchone()
        if pair:
            # The row may have changed while we waited. This note makes push look at it again.
            self.db.execute("INSERT INTO changes (app, db_id) VALUES (%s, %s)", (self.app, pair[0]))
        return pair

    # ---------- small helpers for the tables ----------

    def _find_pair(self, app_id: str) -> Pair | None:
        pair: Pair | None = self.db.execute(
            "SELECT db_id, last_synced FROM id_map WHERE app = %s AND app_id = %s", (self.app, app_id)
        ).fetchone()
        return pair

    def _save_pair(self, app_id: str, db_id: int, values: Values) -> None:
        self.db.execute(
            "INSERT INTO id_map (app, app_id, db_id, last_synced) VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (app, db_id)"
            " DO UPDATE SET app_id = EXCLUDED.app_id, last_synced = EXCLUDED.last_synced",
            (self.app, app_id, db_id, Jsonb(values)),
        )

    def _forget_pair(self, db_id: int) -> None:
        self.db.execute("DELETE FROM id_map WHERE app = %s AND db_id = %s", (self.app, db_id))

    def _find_last_read(self, list_name: str) -> LastRead | None:
        last_read: LastRead | None = self.db.execute(
            "SELECT changed_at, app_id FROM last_read WHERE app = %s AND list = %s", (self.app, list_name)
        ).fetchone()
        return last_read

    def _save_last_read(self, list_name: str, last_read: LastRead) -> None:
        self.db.execute(
            "INSERT INTO last_read (app, list, changed_at, app_id) VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (app, list)"
            " DO UPDATE SET changed_at = EXCLUDED.changed_at, app_id = EXCLUDED.app_id",
            (self.app, list_name, *last_read),
        )

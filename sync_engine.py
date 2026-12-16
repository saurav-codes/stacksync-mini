"""sync_engine.py: the rules that keep one app and Postgres the same.

  pull()   app -> Postgres   read what changed in the app, and save it here
  push()   Postgres -> app   read our notes, and send what changed here
  sync()   pull from every app, then push to every app

The main idea is "last_synced": the values the app had the last time we read it or wrote to it.
If a side still has those values, that side has no news. That tells us who changed what, and it
stops a change from going round in circles.

In the code: "theirs" is the app's values, "ours" is the Postgres values.
"""
import uuid

from psycopg.types.json import Jsonb

from calls import TryLater
from database import connect

FIELDS = ["first_name", "last_name", "email", "phone"]
# Who wins when both sides changed the same field. The customer chooses this.
OWNER = {"first_name": "salesforce", "last_name": "salesforce", "email": "salesforce", "phone": "database"}
BUSY_TRIES = 4


def sync(engines):
    """One round for all apps. Returns what each step did."""
    pulls = [(engine, "pull", engine.pull()) for engine in engines]
    # If a pull stopped early, we have not read all the news. A push could write over it.
    return pulls + [(engine, "push", engine.push()) for engine, _, did in pulls
                    if did["stopped"] == "caught up"]


def clean(values):
    """Salesforce cuts spaces at the ends, so we do too. Then "Bob " and "Bob" are the same."""
    return [(value or "").strip() or None for value in values]


class SyncEngine:
    def __init__(self, connector):
        self.connector, self.app, self.db = connector, connector.name, connect()

    # ---------- pull: app -> Postgres ----------

    def pull(self):
        did = {"created": 0, "updated": 0, "deleted": 0, "unchanged": 0, "api_calls": 0, "stopped": "caught up"}
        calls_before = self.connector.caller.count
        try:
            for list_name in self.connector.lists:
                self._pull_list(list_name, did)
        except TryLater as reason:
            did["stopped"] = str(reason)   # the bookmark is saved, so the next pull goes on from there
        did["api_calls"] = self.connector.caller.count - calls_before
        return did

    def _pull_list(self, list_name, did):
        bookmark = self.db.execute("SELECT changed_at, app_id FROM bookmark WHERE app = %s AND list = %s",
                                   (self.app, list_name)).fetchone()
        for page in self.connector.changes_after(list_name, bookmark):
            with self.db.transaction():   # save the contacts and the bookmark together, or not at all
                for contact in page:
                    did[self._save_contact(contact)] += 1
                if page:
                    self._move_bookmark(list_name, page[-1]["bookmark"])

    def _save_contact(self, contact):
        """Save one contact from the app. Returns what happened."""
        app_id, theirs = contact["id"], clean(contact["values"])
        pair = self._find_pair(app_id) or self._find_lost_create(contact)

        if contact["deleted"]:
            return self._mark_deleted(pair)
        if not pair:
            return self._add_row(app_id, theirs)
        db_id, last_synced = pair
        if theirs == last_synced:
            return "unchanged"   # no news, or our own push coming back
        return self._merge_row(app_id, db_id, last_synced, theirs)

    def _mark_deleted(self, pair):
        if not pair:
            return "unchanged"   # we never had it, or we deleted it ourselves
        db_id = pair[0]
        # Mark the row, don't remove it. Losing customer data by mistake is worse.
        self.db.execute("UPDATE contacts SET deleted = true WHERE id = %s", (db_id,))
        # This app has nothing left to hear about the row.
        self._forget_pair(db_id)
        self.db.execute("DELETE FROM changes WHERE app = %s AND db_id = %s", (self.app, db_id))
        return "deleted"

    def _add_row(self, app_id, theirs):
        db_id = self.db.execute("INSERT INTO contacts (first_name, last_name, email, phone)"
                                " VALUES (%s,%s,%s,%s) RETURNING id", theirs).fetchone()[0]
        self._save_pair(app_id, db_id, theirs)
        return "created"

    def _merge_row(self, app_id, db_id, last_synced, theirs):
        # FOR UPDATE locks the row until we save, so nobody can change it while we decide.
        ours = self.db.execute("SELECT first_name, last_name, email, phone FROM contacts WHERE id = %s"
                               " FOR UPDATE", (db_id,)).fetchone()
        if not ours:
            return "unchanged"   # the row was deleted here. The next push deletes it in the app
        merged = [self._pick_value(db_id, *values) for values in zip(FIELDS, last_synced, clean(ours), theirs)]
        self.db.execute("UPDATE contacts SET first_name = %s, last_name = %s, email = %s, phone = %s"
                        " WHERE id = %s", [*merged, db_id])
        # Save what the app has, not what we merged. If we kept a value of ours, it is still
        # different from the app's, so the next push sends it.
        self._save_pair(app_id, db_id, theirs)
        return "updated"

    def _pick_value(self, db_id, field, last_synced, ours, theirs):
        """Choose the value for one field."""
        if ours == last_synced or ours == theirs:
            return theirs        # only the app changed it, or both sides agree
        if theirs == last_synced:
            return ours          # only Postgres changed it
        # Both changed it. The owner wins, and we keep a record of the value that lost.
        if OWNER[field] == self.app:
            winner, kept, lost = self.app, theirs, ours
        else:
            winner, kept, lost = "database", ours, theirs
        self.db.execute("INSERT INTO conflicts VALUES (%s,%s,%s,%s,%s,%s)",
                        (self.app, db_id, field, winner, kept, lost))
        return kept

    # ---------- push: Postgres -> app ----------

    def push(self):
        did = {"created": 0, "updated": 0, "deleted": 0, "busy": 0, "issues": 0, "api_calls": 0,
               "stopped": "caught up"}
        calls_before = self.connector.caller.count
        to_send = {"created": [], "updated": [], "deleted": []}
        for contact in self._changed_rows():
            kind = self._what_to_send(contact)
            if kind:
                to_send[kind].append(contact)
            else:
                self._cross_off(contact)
        try:
            for kind, contacts in to_send.items():
                for start in range(0, len(contacts), self.connector.batch):
                    self._send(kind, contacts[start:start + self.connector.batch], did)
        except TryLater as reason:
            did["stopped"] = str(reason)   # we still have the notes, so the next push sends the rest
        did["api_calls"] = self.connector.caller.count - calls_before
        return did

    def _changed_rows(self):
        """The rows we have notes about. Five edits to one row are five notes, but one row here."""
        rows = self.db.execute("""
            SELECT note.db_id, note.ids, c.id IS NULL OR c.deleted, pair.app_id, pair.last_synced, pair.create_key,
                   c.first_name, c.last_name, c.email, c.phone
            FROM (SELECT db_id, array_agg(id) AS ids FROM changes WHERE app = %s GROUP BY db_id) note
                 LEFT JOIN contacts c ON c.id = note.db_id
                 LEFT JOIN id_map pair ON pair.db_id = note.db_id AND pair.app = %s
            ORDER BY note.db_id""", (self.app, self.app)).fetchall()
        return [{"db_id": db_id, "note_ids": note_ids, "gone": gone, "id": app_id, "last_synced": last_synced,
                 "ours": clean(ours),
                 "key": key or str(uuid.uuid4())}   # if we sent this row before, use the same key
                for db_id, note_ids, gone, app_id, last_synced, key, *ours in rows]

    def _what_to_send(self, contact):
        app_has_it = contact["id"] is not None
        if contact["gone"]:
            return "deleted" if app_has_it else None
        if not app_has_it:
            contact["values"] = dict(zip(FIELDS, contact["ours"]))
            return "created"
        # Only the fields we changed, so we don't write old values over the others.
        contact["values"] = {field: new for field, new, old
                             in zip(FIELDS, contact["ours"], contact["last_synced"]) if new != old}
        return "updated" if contact["values"] else None

    def _send(self, kind, contacts, did):
        """Send one batch. Contacts that are busy get a few more tries."""
        if kind == "created":
            self._remember_create(contacts)
        for attempt in range(BUSY_TRIES):
            answers = self.connector.write(kind, contacts)
            with self.db.transaction():
                for contact, (answer, detail) in zip(contacts, answers):
                    self._save_answer(kind, contact, answer, detail, did)
            contacts = [contact for contact, (answer, _) in zip(contacts, answers) if answer == "busy"]
            if not contacts:
                return
            self.connector.caller.wait(attempt)
        did["stopped"] = "some rows are still busy and wait for the next push"

    def _save_answer(self, kind, contact, answer, detail, did):
        if answer == "busy":
            did["busy"] += 1     # keep the note, so we can't forget this row
            return
        self._cross_off(contact)
        if answer == "refused":
            # Trying again won't fix bad data. When a person fixes the row, Postgres writes a new note.
            code, message = detail
            self.db.execute("INSERT INTO issues VALUES (%s,%s,%s,%s,%s)",
                            (self.app, contact["db_id"], Jsonb(contact["ours"]), code, message))
            did["issues"] += 1
            return
        if kind == "deleted":
            self._forget_pair(contact["db_id"])
        else:
            self._save_pair(detail, contact["db_id"], contact["ours"])   # detail is the id in the app
        did[kind] += 1

    def _cross_off(self, contact):
        """Done with this row. Delete the notes we read. A newer edit has a newer note, and it stays."""
        self.db.execute("DELETE FROM changes WHERE id = ANY(%s)", (contact["note_ids"],))
        self.db.execute("DELETE FROM issues WHERE app = %s AND db_id = %s", (self.app, contact["db_id"]))

    # ---------- when the reply to a create gets lost ----------

    def _remember_create(self, contacts):
        """Before we send new contacts, write down what we send. If the reply gets lost, we still know."""
        self.db.cursor().executemany("INSERT INTO id_map VALUES (%s,NULL,%s,%s,%s) ON CONFLICT DO NOTHING",
                                     [(self.app, c["db_id"], Jsonb(c["ours"]), c["key"]) for c in contacts])

    def _find_lost_create(self, contact):
        """Is this a contact we created, but never got the reply for? Then connect it to its row."""
        pair = self.db.execute("UPDATE id_map SET app_id = %s WHERE app = %s AND create_key = %s AND app_id IS NULL"
                               " RETURNING db_id, last_synced", (contact["id"], self.app, contact["key"])).fetchone()
        if pair:
            # The row may have changed while we waited. This note makes push look at it again.
            self.db.execute("INSERT INTO changes (app, db_id) VALUES (%s,%s)", (self.app, pair[0]))
        return pair

    # ---------- small helpers for the tables ----------

    def _find_pair(self, app_id):
        return self.db.execute("SELECT db_id, last_synced FROM id_map WHERE app = %s AND app_id = %s",
                               (self.app, app_id)).fetchone()

    def _save_pair(self, app_id, db_id, values):
        self.db.execute("INSERT INTO id_map VALUES (%s,%s,%s,%s) ON CONFLICT (app, db_id)"
                        " DO UPDATE SET app_id = EXCLUDED.app_id, last_synced = EXCLUDED.last_synced",
                        (self.app, app_id, db_id, Jsonb(values)))

    def _forget_pair(self, db_id):
        self.db.execute("DELETE FROM id_map WHERE app = %s AND db_id = %s", (self.app, db_id))

    def _move_bookmark(self, list_name, bookmark):
        self.db.execute("INSERT INTO bookmark VALUES (%s,%s,%s,%s) ON CONFLICT (app, list)"
                        " DO UPDATE SET changed_at = EXCLUDED.changed_at, app_id = EXCLUDED.app_id",
                        (self.app, list_name, *bookmark))

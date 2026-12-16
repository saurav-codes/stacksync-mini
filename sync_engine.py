"""sync_engine.py: keeps contacts the same in Postgres and one app, such as Salesforce.

Postgres sits in the middle. Each app gets its own engine, and the engines never talk to each
other. A change from one app lands in Postgres, and the other app's engine carries it on.

Six Postgres tables:

  contacts     the customer's table: our own integer id, the fields, a deleted flag
  id_map       which contact in which app is which row, plus the last synced values
  changes      which rows changed since the last push, one note per app, written by a trigger
  bookmark     per app, and per list in that app: the time and id of the last contact we read
  issues       rows an app refused as bad data, and why
  conflicts    the losing value each time both sides changed the same field

pull(), app -> Postgres, does the first load and every later one with the same code:
  1. ask the app for everything after the bookmark, oldest first, deleted contacts included
  2. per contact: new -> insert, changed -> merge, same as last synced -> skip, deleted -> flag it
  3. after each page, save the bookmark together with the data

push(), Postgres -> app. Run it after pull(), because pull() settles the conflicts:
  1. read our notes in changes, and compare those rows with their last synced values
  2. send them in batches: new -> create, changed -> update, deleted -> delete
  3. per contact: ok -> save as synced, busy -> retry, refused -> issues

One idea stops a change from bouncing back and forth: "last_synced" in id_map is what the app
held after our last read or write. If a side still equals it, that side has no news to copy.
"""
import re

import psycopg
from psycopg.types.json import Jsonb

from calls import TryLater

DATABASE = "dbname=stacksync_mini"   # a local Postgres database
FIELDS = ["first_name", "last_name", "email", "phone"]   # the fields we copy
# Who wins when both sides changed the same field. A business choice, not a technical one.
OWNER = {"first_name": "salesforce", "last_name": "salesforce", "email": "salesforce", "phone": "database"}
BUSY_TRIES = 4    # the first try plus 3 retries


def connect():
    # autocommit: each statement saves at once, except inside a "with db.transaction()" block,
    # which saves everything in it together. No transaction stays open during an API call.
    return psycopg.connect(DATABASE, autocommit=True)


def reset_tables(*apps):
    """Start from empty tables. The demos call this first; a real sync never would."""
    with connect() as db:
        db.execute("""
            DROP TABLE IF EXISTS contacts, id_map, changes, bookmark, issues, conflicts;
            CREATE TABLE contacts (id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, first_name TEXT,
                                   last_name TEXT, email TEXT, phone TEXT, deleted BOOLEAN DEFAULT false);
            CREATE TABLE id_map (app TEXT, app_id TEXT, db_id BIGINT, last_synced JSONB,
                                 PRIMARY KEY (app, app_id), UNIQUE (app, db_id));
            CREATE TABLE bookmark (app TEXT, list TEXT, changed_at TEXT, app_id TEXT, PRIMARY KEY (app, list));
            CREATE TABLE issues (app TEXT, db_id BIGINT, refused JSONB, code TEXT, message TEXT,
                                 PRIMARY KEY (app, db_id));
            CREATE TABLE conflicts (app TEXT, db_id BIGINT, field TEXT, winner TEXT, kept TEXT, lost TEXT);

            -- Postgres runs this after every insert, update or delete on contacts, whoever made it.
            -- It writes one note per app, so each app can cross off its own.
            CREATE TABLE changes (id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, app TEXT, db_id BIGINT);
            CREATE OR REPLACE FUNCTION log_change() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    INSERT INTO changes (app, db_id) SELECT unnest(TG_ARGV), COALESCE(NEW.id, OLD.id);
                    RETURN NULL;
                END $$;""")
        names = ", ".join(f"'{app}'" for app in apps)
        db.execute(f"""CREATE TRIGGER log_change AFTER INSERT OR UPDATE OR DELETE ON contacts
                       FOR EACH ROW EXECUTE FUNCTION log_change({names})""")


class SyncEngine:
    def __init__(self, connector):
        self.connector, self.app, self.db = connector, connector.name, connect()

    def pull(self):
        """Apply every change in the app since the bookmark. Returns what it did."""
        did = {"created": 0, "updated": 0, "deleted": 0, "unchanged": 0, "api_calls": 0,
               "stopped": "caught up"}
        calls_before = self.connector.caller.count
        try:
            for name in self.connector.lists:
                self._pull_list(name, did)
        except TryLater as reason:
            did["stopped"] = str(reason)   # the bookmark is saved, so the next pull goes on from here
        did["api_calls"] = self.connector.caller.count - calls_before
        return did

    def _pull_list(self, name, did):
        bookmark = self.db.execute("SELECT changed_at, app_id FROM bookmark WHERE app = %s AND list = %s",
                                   (self.app, name)).fetchone()
        for page in self.connector.changes_after(name, bookmark):
            with self.db.transaction():   # data, id_map and bookmark are saved together, or not at all
                for contact in page:
                    did[self._apply(contact)] += 1
                if page:
                    self.db.execute("INSERT INTO bookmark VALUES (%s,%s,%s,%s) ON CONFLICT (app, list) DO UPDATE"
                                    " SET changed_at = EXCLUDED.changed_at, app_id = EXCLUDED.app_id",
                                    (self.app, name, *page[-1]["bookmark"]))

    def _apply(self, contact):
        app_id, theirs = contact["id"], contact["values"]
        mapped = self.db.execute("SELECT db_id, last_synced FROM id_map WHERE app = %s AND app_id = %s",
                                 (self.app, app_id)).fetchone()
        if contact["deleted"]:
            if not mapped:
                return "unchanged"   # we never had it, or this is our own delete coming back
            # Flag it, don't remove it: deleting customer data by mistake is the worse error.
            self.db.execute("UPDATE contacts SET deleted = true WHERE id = %s", (mapped[0],))
            # The pair is gone. Without it, push() won't send this delete back.
            self._forget_pair(mapped[0])
            # Nothing is left to send for this row. An old note here would look like a create
            # that is still waiting for its reply.
            self.db.execute("DELETE FROM changes WHERE app = %s AND db_id = %s", (self.app, mapped[0]))
            return "deleted"

        our_key = re.fullmatch(r"db-([1-9][0-9]{0,17})", contact["key"] or "")
        if not mapped and our_key and self._create_unanswered(int(our_key[1])):
            # push() created this but never got the reply. Link it to its row, don't insert a copy.
            self._save_synced(app_id, int(our_key[1]), theirs)
            return "unchanged"
        if not mapped:
            db_id = self.db.execute("INSERT INTO contacts (first_name, last_name, email, phone)"
                                    " VALUES (%s,%s,%s,%s) RETURNING id", theirs).fetchone()[0]
            self._save_synced(app_id, db_id, theirs)
            return "created"

        db_id, synced = mapped
        if theirs == synced:
            return "unchanged"       # no field we copy has changed, or our own push is coming back
        # FOR UPDATE locks the row until this page is saved, so the customer's app can't
        # change it between our read here and our write below.
        ours = self.db.execute("SELECT first_name, last_name, email, phone FROM contacts WHERE id = %s"
                               " FOR UPDATE", (db_id,)).fetchone()
        if not ours:
            return "unchanged"       # this row was deleted; the next push() deletes the contact
        merged = [self._merge(db_id, *field) for field in zip(FIELDS, synced, ours, theirs)]
        self.db.execute("UPDATE contacts SET first_name = %s, last_name = %s, email = %s, phone = %s"
                        " WHERE id = %s", [*merged, db_id])
        # Save what the app holds, not the merged row. Any Postgres edit that survived the
        # merge still differs from it, so the next push() sends that edit.
        self._save_synced(app_id, db_id, theirs)
        return "updated"

    def _merge(self, db_id, field, synced, ours, theirs):
        """Pick one field's value. The last synced value tells us which side changed it."""
        if ours == synced or ours == theirs:
            return theirs            # Postgres didn't change it, or both made the same edit
        if theirs == synced:
            return ours              # only Postgres changed it
        winner = self.app if OWNER[field] == self.app else "database"
        kept, lost = (theirs, ours) if winner == self.app else (ours, theirs)
        self.db.execute("INSERT INTO conflicts VALUES (%s,%s,%s,%s,%s,%s)",
                        (self.app, db_id, field, winner, kept, lost))
        return kept

    def _save_synced(self, app_id, db_id, values):
        self.db.execute("INSERT INTO id_map VALUES (%s,%s,%s,%s) ON CONFLICT (app, app_id)"
                        " DO UPDATE SET last_synced = EXCLUDED.last_synced",
                        (self.app, app_id, db_id, Jsonb(values)))

    def _create_unanswered(self, db_id):
        """Are we still waiting to hear about this row? Anyone can type our key into the app, so the
        key alone proves nothing. A create with no reply still has its note, and no pair yet."""
        return self.db.execute("""SELECT 1 FROM changes WHERE app = %s AND db_id = %s AND NOT EXISTS
                                  (SELECT 1 FROM id_map WHERE app = %s AND db_id = %s)""",
                               (self.app, db_id, self.app, db_id)).fetchone()

    def _forget_pair(self, db_id):
        self.db.execute("DELETE FROM id_map WHERE app = %s AND db_id = %s", (self.app, db_id))

    def push(self):
        """Send every change in Postgres the app doesn't have yet. Returns what it did."""
        did = {"created": 0, "updated": 0, "deleted": 0, "busy": 0, "issues": 0,
               "api_calls": 0, "stopped": "caught up"}
        calls_before = self.connector.caller.count
        work = {"created": [], "updated": [], "deleted": []}

        # Read only the rows the trigger wrote down, not the whole table. Five edits to one row
        # are five notes but one row here, so the app gets one write with the latest values.
        rows = self.db.execute("""
            SELECT n.db_id, n.notes, c.id IS NULL OR c.deleted AS gone, m.app_id, m.last_synced,
                   c.first_name, c.last_name, c.email, c.phone
            FROM (SELECT db_id, array_agg(id) AS notes FROM changes WHERE app = %s GROUP BY db_id) n
                 LEFT JOIN contacts c ON c.id = n.db_id
                 LEFT JOIN id_map m ON m.db_id = n.db_id AND m.app = %s
            ORDER BY n.db_id""", (self.app, self.app)).fetchall()
        for db_id, notes, gone, app_id, synced, *ours in rows:
            contact = {"db_id": db_id, "id": app_id, "notes": notes, "row": ours}
            if (gone and not app_id) or (not gone and ours == synced):
                self._done(contact)   # no news: pull() wrote this, or the edit was undone
            elif gone:
                work["deleted"].append(contact)
            elif not app_id:
                # The key comes from our own row id, so a create that is sent twice has the same key.
                work["created"].append({**contact, "key": f"db-{db_id}", "values": dict(zip(FIELDS, ours))})
            else:
                # Send only the fields we changed, so we don't write old values over the others.
                changed = {f: new for f, new, old in zip(FIELDS, ours, synced) if new != old}
                work["updated"].append({**contact, "values": changed})

        size = self.connector.batch
        try:
            for kind, contacts in work.items():
                for i in range(0, len(contacts), size):
                    self._send(kind, contacts[i:i + size], did)
        except TryLater as reason:
            did["stopped"] = str(reason)   # the notes not sent are still there for the next push
        did["api_calls"] = self.connector.caller.count - calls_before
        return did

    def _done(self, contact):
        """This change is handled. Throw away its notes, and any older issue of the same row."""
        # Exactly the notes we read. An edit made during the API call has a new note, and it stays.
        self.db.execute("DELETE FROM changes WHERE id = ANY(%s)", (contact["notes"],))
        self.db.execute("DELETE FROM issues WHERE app = %s AND db_id = %s", (self.app, contact["db_id"]))

    def _send(self, kind, contacts, did):
        """Send one batch and handle the answer for each contact."""
        for attempt in range(BUSY_TRIES):
            answers = self.connector.write(kind, contacts)
            busy = []
            with self.db.transaction():
                for contact, (answer, detail) in zip(contacts, answers):
                    if answer == "busy":
                        busy.append(contact)   # its notes stay, so it can't get lost
                        continue
                    self._done(contact)
                    if answer == "refused":
                        # Bad data. Retrying can't fix it, so keep it for a person to look at.
                        # Their fix is an edit, the trigger notes it, and push sends the row again.
                        self.db.execute("INSERT INTO issues VALUES (%s,%s,%s,%s,%s)",
                                        (self.app, contact["db_id"], Jsonb(contact["row"]), *detail))
                        did["issues"] += 1
                    elif kind == "deleted":
                        self._forget_pair(contact["db_id"])
                        did["deleted"] += 1
                    else:
                        self._save_synced(detail, contact["db_id"], contact["row"])
                        did[kind] += 1
            if not busy:
                return
            did["busy"] += len(busy)
            contacts = busy
            self.connector.caller.wait(attempt)   # longer each time
        did["stopped"] = "some rows are still busy and wait for the next push"

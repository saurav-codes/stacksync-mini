"""sync_engine.py: steps 2 and 3 of stacksync-mini. Keeps Contacts the same in Salesforce and Postgres.

Six Postgres tables:

  contacts     the customer's table: our own integer id, the copied fields, a deleted flag
  id_map       which Salesforce Id is which database row, plus the last synced values
  changes      which database rows changed since the last push, written by a trigger
  bookmark     one row: the (SystemModstamp, Id) of the last record we applied
  issues       rows Salesforce refused as bad data, and why
  conflicts    the losing value each time both sides changed the same field

pull(), Salesforce -> database, does the first load and every later poll with the same code:
  1. ask Salesforce for everything after the bookmark, oldest first, deleted rows included
  2. per record: new -> insert, changed -> merge, same as last synced -> skip, deleted -> flag it
  3. after each page, save the bookmark in the same transaction as the data

push(), database -> Salesforce. Run it after pull(), because pull() settles the conflicts:
  1. read the changes table, and compare those rows with their last synced values
  2. send them in batches of 200: new -> create, changed -> update, deleted -> delete
  3. per record: ok -> save as synced, locked -> retry, bad data -> issues

One idea stops a change from bouncing back and forth: "last_synced" in id_map is what Salesforce
held after our last read or write. If a side still equals it, that side has no news to copy.
"""
import psycopg
from psycopg.types.json import Jsonb

from fake_salesforce import API, to_api_time

DATABASE = "dbname=stacksync_mini"   # a local Postgres database
SYNCED = ["FirstName", "LastName", "Email", "Phone"]   # the fields we copy
# Who wins when both sides changed the same field. A business choice, not a technical one.
OWNER = {"FirstName": "salesforce", "LastName": "salesforce", "Email": "salesforce", "Phone": "database"}
BATCH = 200       # the most records Salesforce takes in one write call
LOCK_TRIES = 4    # the first try plus 3 retries


class SyncEngine:
    def __init__(self, sf, clock, page_size=2000):
        self.sf, self.clock, self.page_size = sf, clock, page_size
        # autocommit: each statement saves at once, except inside a "with self.db.transaction()"
        # block, which saves everything in it together. No transaction stays open during an API call.
        self.db = psycopg.connect(DATABASE, autocommit=True)

    def reset_tables(self):
        """Start from empty tables. The demos call this first; a real sync never would."""
        self.db.execute("""
            DROP TABLE IF EXISTS contacts, id_map, changes, bookmark, issues, conflicts;
            CREATE TABLE contacts (id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, first_name TEXT,
                                   last_name TEXT, email TEXT, phone TEXT, deleted BOOLEAN DEFAULT false);
            CREATE TABLE id_map (sf_id TEXT PRIMARY KEY, db_id BIGINT UNIQUE, last_synced JSONB);
            CREATE TABLE bookmark (only_row INTEGER PRIMARY KEY CHECK (only_row = 1),
                                 changed_at TEXT, sf_id TEXT);
            CREATE TABLE issues (db_id BIGINT PRIMARY KEY, refused JSONB, code TEXT, message TEXT);
            CREATE TABLE conflicts (db_id BIGINT, field TEXT, winner TEXT, kept TEXT, lost TEXT);

            -- Postgres runs this after every insert, update or delete on contacts, whoever made it.
            CREATE TABLE changes (id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, db_id BIGINT);
            CREATE OR REPLACE FUNCTION log_change() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    INSERT INTO changes (db_id) VALUES (COALESCE(NEW.id, OLD.id));
                    RETURN NULL;
                END $$;
            CREATE TRIGGER log_change AFTER INSERT OR UPDATE OR DELETE ON contacts
                FOR EACH ROW EXECUTE FUNCTION log_change();""")

    def pull(self):
        """Apply every Salesforce change since the bookmark. Returns what it did."""
        did = {"created": 0, "updated": 0, "deleted": 0, "unchanged": 0, "api_calls": 0,
               "stopped": "caught up"}

        soql = ("SELECT Id, FirstName, LastName, Email, Phone, External_Id__c, IsDeleted, SystemModstamp"
                " FROM Contact")
        bookmark = self.db.execute("SELECT changed_at, sf_id FROM bookmark").fetchone()
        if bookmark:
            # Timestamp alone is not enough: thousands of rows can share one second.
            t = bookmark[0][:19] + "Z"
            soql += f" WHERE SystemModstamp > {t} OR (SystemModstamp = {t} AND Id > '{bookmark[1]}')"
        soql += " ORDER BY SystemModstamp, Id"

        # Rows stamped in the current second are left for the next pull. More rows can still
        # get this same second, some with a smaller Id than our bookmark, and we would skip them.
        this_second = to_api_time(self.clock())

        # /queryAll, not /query: it is the only one that shows deleted rows.
        call = ("GET", f"{API}/queryAll", {"q": soql}, None,
                {"Sforce-Query-Options": f"batchSize={self.page_size}"})
        while True:
            status, _, page = self.sf.request(*call)
            if status == 403:
                # Out of API calls. The bookmark is saved, so the next pull continues from here.
                did["stopped"] = "API allowance used up"
                break
            if status != 200:
                raise RuntimeError(page)
            did["api_calls"] += 1

            ready = [r for r in page["records"] if r["SystemModstamp"] < this_second]
            with self.db.transaction():   # data, id_map and bookmark are saved together, or not at all
                for record in ready:
                    did[self._apply(record)] += 1
                if ready:
                    self.db.execute("INSERT INTO bookmark VALUES (1, %s, %s) ON CONFLICT (only_row)"
                                    " DO UPDATE SET changed_at = EXCLUDED.changed_at, sf_id = EXCLUDED.sf_id",
                                    (ready[-1]["SystemModstamp"], ready[-1]["Id"]))

            if len(ready) < len(page["records"]):
                did["stopped"] = "rows from the current second wait for the next pull"
                break
            if page["done"]:
                break
            call = ("GET", page["nextRecordsUrl"])
        return did

    def _apply(self, record):
        mapped = self.db.execute("SELECT db_id, last_synced FROM id_map WHERE sf_id = %s",
                                 (record["Id"],)).fetchone()
        if record["IsDeleted"]:
            if not mapped:
                return "unchanged"   # we never had it, or this is our own delete coming back
            # Flag it, don't remove it: deleting customer data by mistake is the worse error.
            self.db.execute("UPDATE contacts SET deleted = true WHERE id = %s", (mapped[0],))
            # The pair is gone. Without a map row, push() won't send this delete back.
            self.db.execute("DELETE FROM id_map WHERE db_id = %s", (mapped[0],))
            return "deleted"

        theirs = [record[f] for f in SYNCED]
        external_id = record["External_Id__c"] or ""
        if not mapped and external_id.startswith("db-"):
            # push() created this but never got the reply. Link it to its row, don't insert a copy.
            self._save_synced(record["Id"], int(external_id[3:]), theirs)
            return "unchanged"
        if not mapped:
            db_id = self.db.execute("INSERT INTO contacts (first_name, last_name, email, phone)"
                                    " VALUES (%s,%s,%s,%s) RETURNING id", theirs).fetchone()[0]
            self._save_synced(record["Id"], db_id, theirs)
            return "created"

        db_id, synced = mapped
        if theirs == synced:
            return "unchanged"       # automation touched the row, or our own push is coming back
        # FOR UPDATE locks the row until this page is saved, so the customer's app can't
        # change it between our read here and our write below.
        ours = self.db.execute("SELECT first_name, last_name, email, phone FROM contacts WHERE id = %s"
                               " FOR UPDATE", (db_id,)).fetchone()
        if not ours:
            return "unchanged"       # the app deleted this row; the next push() deletes the contact
        merged = [self._merge(db_id, *field) for field in zip(SYNCED, synced, ours, theirs)]
        self.db.execute("UPDATE contacts SET first_name = %s, last_name = %s, email = %s, phone = %s"
                        " WHERE id = %s", [*merged, db_id])
        # Save what Salesforce holds, not the merged row. Any database edit that survived
        # the merge still differs from it, so the next push() sends that edit.
        self._save_synced(record["Id"], db_id, theirs)
        return "updated"

    def _merge(self, db_id, field, synced, ours, theirs):
        """Pick one field's value. The last synced value tells us which side changed it."""
        if ours == synced or ours == theirs:
            return theirs            # the database didn't change it, or both made the same edit
        if theirs == synced:
            return ours              # only the database changed it
        winner = OWNER[field]
        kept, lost = (ours, theirs) if winner == "database" else (theirs, ours)
        self.db.execute("INSERT INTO conflicts VALUES (%s,%s,%s,%s,%s)", (db_id, field, winner, kept, lost))
        return kept

    def _save_synced(self, sf_id, db_id, values):
        self.db.execute("INSERT INTO id_map VALUES (%s,%s,%s) ON CONFLICT (sf_id)"
                        " DO UPDATE SET last_synced = EXCLUDED.last_synced", (sf_id, db_id, Jsonb(values)))

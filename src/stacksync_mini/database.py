"""The Postgres tables.

contacts     the customer's own table
changes      notes: "this row changed". Postgres writes them, one for each app
id_map       which contact in which app is which row, and the values we last synced
last_read    the last contact we read in each app, so the next pull goes on from there
issues       rows an app refused, and why
conflicts    the value that lost when both sides changed the same field
"""

import psycopg
from psycopg import sql

DATABASE = "dbname=stacksync_mini"

TABLES = """
    DROP TABLE IF EXISTS contacts, changes, id_map, last_read, issues, conflicts;

    CREATE TABLE contacts (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        first_name TEXT, last_name TEXT, email TEXT, phone TEXT,
        deleted BOOLEAN DEFAULT false);

    CREATE TABLE changes (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        app TEXT, db_id BIGINT);

    -- An empty app_id means: we sent this new contact, and the reply has not come yet.
    -- create_key is a long random name we put on a contact we create, so we can find it again.
    CREATE TABLE id_map (
        app TEXT, app_id TEXT, db_id BIGINT, last_synced JSONB, create_key TEXT,
        PRIMARY KEY (app, db_id), UNIQUE (app, app_id));

    CREATE TABLE last_read (
        app TEXT, list TEXT, changed_at TEXT, app_id TEXT,
        PRIMARY KEY (app, list));

    CREATE TABLE issues (
        app TEXT, db_id BIGINT, refused JSONB, code TEXT, message TEXT,
        PRIMARY KEY (app, db_id));

    CREATE TABLE conflicts (
        app TEXT, db_id BIGINT, field TEXT, winner TEXT, kept TEXT, lost TEXT);

    -- Writes one note for each app. TG_ARGV is the list of app names.
    CREATE OR REPLACE FUNCTION log_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO changes (app, db_id) SELECT unnest(TG_ARGV), COALESCE(NEW.id, OLD.id);
            RETURN NULL;
        END $$;
"""


def connect() -> psycopg.Connection:
    # autocommit: every statement is saved at once. To save several together, or none of them,
    # put them inside "with db.transaction()".
    return psycopg.connect(DATABASE, autocommit=True)


def reset_tables(*apps: str) -> None:
    """Start from empty tables. Only the demos do this."""
    names = sql.SQL(", ").join(sql.Literal(app) for app in apps)
    trigger = sql.SQL(
        "CREATE TRIGGER log_change AFTER INSERT OR UPDATE OR DELETE ON contacts"
        " FOR EACH ROW EXECUTE FUNCTION log_change({})"
    ).format(names)
    with connect() as db:
        db.execute(TABLES)
        # Postgres runs log_change after every change to contacts, no matter who made it.
        db.execute(trigger)

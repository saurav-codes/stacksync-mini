"""Small things the demos share."""

import calendar
from typing import Any, Protocol

import psycopg
from psycopg import sql


class Clock:
    """A clock we move by hand, so a demo never has to wait."""

    def __init__(self) -> None:
        self.now = calendar.timegm((2026, 12, 16, 10, 0, 0))

    def __call__(self) -> int:
        return self.now


class Rows(Protocol):
    """The answer to a query, from Postgres or from SQLite."""

    def fetchone(self) -> Any: ...


def title(text: str) -> None:
    print(f"\n=== {text} ===")


def print_wait(seconds: float) -> None:
    print(f"    wait {seconds:.1f} seconds (we only print it)")


def one_value(rows: Rows) -> Any:
    """For a query that gives exactly one value, like a count."""
    return rows.fetchone()[0]


def edit_row(app: psycopg.Connection, db_id: int, **values: Any) -> None:
    """The customer's app changes a row in its own database."""
    sets = sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(column)) for column in values)
    app.execute(sql.SQL("UPDATE contacts SET {} WHERE id = %s").format(sets), [*values.values(), db_id])

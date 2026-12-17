"""Small things the demos share."""

import calendar
from http.server import BaseHTTPRequestHandler
from typing import Any, Protocol

import psycopg
from psycopg import sql

# Both web pages use this port on purpose. They empty the same database, so the port stops two at once.
PORT = 8000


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


class LocalPage(BaseHTTPRequestHandler):
    """A web page for this laptop only."""

    def from_our_page(self) -> bool:
        # Only our own page may press the buttons. Without this, any website open in the browser could.
        # The page works at 127.0.0.1 and at localhost, the two names people type.
        hosts = (f"127.0.0.1:{PORT}", f"localhost:{PORT}")
        return self.headers["Host"] in hosts and self.headers["Origin"] == f"http://{self.headers['Host']}"

    def reply(self, status: int, kind: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        pass

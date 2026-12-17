"""The few shapes that the engine and the connectors pass to each other."""

from dataclasses import dataclass, field
from typing import Literal

FIELDS = ["first_name", "last_name", "email", "phone"]  # the fields we sync, in this order everywhere

type Values = list[str | None]  # one value for each field in FIELDS
type LastRead = tuple[str, str]  # when the last contact we read changed, and its id
type Kind = Literal["created", "updated", "deleted"]


@dataclass
class AppContact:
    """A contact we read from an app."""

    app_id: str
    values: Values
    last_read: LastRead  # if this is the last contact we read, we save this
    deleted: bool = False
    create_key: str | None = None  # the key we put on it, if we created it


@dataclass
class Change:
    """A row that changed in Postgres, and what we know about it."""

    db_id: int
    note_ids: list[int]
    ours: Values
    deleted: bool
    app_id: str | None  # None: the app does not have it, as far as we know
    last_synced: Values | None
    create_key: str
    to_write: dict[str, str | None] = field(default_factory=dict)  # only the fields we send


@dataclass
class Saved:
    """The app did it. A create or an update gives the id in the app."""

    app_id: str | None = None


@dataclass
class Busy:
    """The app can't change this contact right now. Trying again can work."""


@dataclass
class Refused:
    """Bad data. Trying again won't help."""

    code: str
    message: str


type Answer = Saved | Busy | Refused

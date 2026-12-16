"""One connector per app. A connector translates between the engine and one app's API.

To add an app, write a class with the five things in Connector. The engine does not change.
"""

from collections.abc import Iterator
from typing import Protocol

from stacksync_mini.calls import Caller
from stacksync_mini.contact import Answer, AppContact, Bookmark, Change, Kind


class Connector(Protocol):
    name: str  # how this app is called in our tables
    batch: int  # how many contacts fit in one write
    lists: tuple[str, ...]  # the lists to read. Each one has its own bookmark
    caller: Caller

    def changes_after(self, list_name: str, bookmark: Bookmark | None) -> Iterator[list[AppContact]]:
        """Give pages of contacts that changed after the bookmark, oldest first."""
        ...

    def write(self, kind: Kind, changes: list[Change]) -> list[Answer]:
        """Create, update or delete contacts. Gives one answer for each, in the same order."""
        ...

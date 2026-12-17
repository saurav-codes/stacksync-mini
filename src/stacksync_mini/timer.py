"""How long to wait before the next round of the sync.

We poll more often while data changes, and less often when it is quiet: once a second while there
is news, and once every five seconds after three quiet rounds in a row. Any news makes it fast again.
"""

from collections.abc import Sequence

from stacksync_mini.engine import CAUGHT_UP, Report, SyncEngine

FAST_SECONDS = 1
SLOW_SECONDS = 5
QUIET_ROUNDS = 3  # quiet rounds in a row before we slow down
NEWS = ("created", "updated", "deleted", "busy", "issues")  # what a pull or push counts when it found work


def was_quiet(did: Sequence[tuple[SyncEngine, str, Report]]) -> bool:
    """A quiet round read no changed contact, sent nothing, and every pull and push caught up."""
    return all(
        report["stopped"] == CAUGHT_UP and not any(report.get(what) for what in NEWS) for _, _, report in did
    )


def seconds_to_wait(quiet_rounds: int) -> int:
    return SLOW_SECONDS if quiet_rounds >= QUIET_ROUNDS else FAST_SECONDS

"""Makes one API call safely. Every connector sends its calls through here.

no reply      It may or may not have worked. Send it again. That is safe, because every write
              we make gives the same result when it is sent twice.
app is busy   It says 429 (too many calls) or 503 (down for a moment). Wait, then try again.
still bad     Stop this run with TryLater. Nothing is lost: we still know the last contact we read, and
              we still have the notes, so the next run goes on from the same place.
"""

import random
import time
from collections.abc import Callable
from typing import Any

TRIES = 5
BUSY = (429, 503)

type Reply = tuple[int, dict[str, str], Any]  # status, headers, JSON


class TryLater(Exception):
    """Stop this run. The message says why."""


class Caller:
    def __init__(self, request: Callable[..., Reply], sleep: Callable[[float], None] = time.sleep) -> None:
        self.request = request
        self.sleep = sleep
        self.count = 0  # calls that got a real answer

    def call(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Reply:
        problem = ""
        for attempt in range(TRIES):
            if attempt:
                self.wait(attempt - 1)
            try:
                reply = self.request(method, path, params, body, headers)
            except (TimeoutError, ConnectionError):
                problem = "the app is not answering"
                continue
            if reply[0] in BUSY:
                problem = "the app is too busy"
                continue
            self.count += 1
            return reply
        raise TryLater(problem)

    def wait(self, attempt: int) -> None:
        """Wait about 1, 2, 4, then 8 seconds. The random part stops many workers retrying together."""
        self.sleep(2**attempt * random.uniform(0.5, 1.5))

"""calls.py: makes one API call safely. Every connector sends its calls through here.

Three things go wrong with calls all the time, and each has one answer:

  no reply     the call may or may not have worked. Send it again. That is safe only because
               every write we make gives the same result when it is sent twice.
  app is busy  it says 429 (too many calls at once) or 503 (down for a moment). Wait, try again.
  still bad    stop this run with TryLater. Nothing is lost: pull keeps its bookmark and push
               keeps its notes, so the next run goes on from the same place.
"""
import random
import time

TRIES = 5


class TryLater(Exception):
    """Stop this run. The message says why."""


class Caller:
    def __init__(self, request, sleep=time.sleep):
        self.request, self.sleep = request, sleep
        self.count = 0      # calls that got a real answer

    def wait(self, attempt):
        """Wait about 1, 2, 4, then 8 seconds. The random part stops many workers retrying together."""
        self.sleep(2 ** attempt * random.uniform(0.5, 1.5))

    def call(self, *request):
        for attempt in range(TRIES):
            try:
                status, headers, body = self.request(*request)
            except (TimeoutError, ConnectionError):
                status = None
            if status not in (None, 429, 503):
                self.count += 1
                return status, headers, body
            if attempt < TRIES - 1:
                self.wait(attempt)
        raise TryLater("the app is not answering" if status is None else "the app is too busy")

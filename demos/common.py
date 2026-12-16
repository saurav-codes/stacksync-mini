"""Small things every demo uses."""

import calendar


class Clock:
    """A clock we move by hand, so a demo never has to wait."""

    def __init__(self) -> None:
        self.now = calendar.timegm((2026, 12, 16, 10, 0, 0))

    def __call__(self) -> int:
        return self.now


def title(text: str) -> None:
    print(f"\n=== {text} ===")

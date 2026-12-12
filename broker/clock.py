"""Simulated clock.

Time is an integer number of seconds since the Unix epoch (UTC). Nothing in
the broker reads the real clock or sleeps, so a week of jobs runs in seconds.
"""


class SimClock:
    def __init__(self, now: int = 0) -> None:
        self.now = int(now)

    def advance_to(self, t: int) -> None:
        """Move time forward. Time never goes backwards."""
        t = int(t)
        if t < self.now:
            raise ValueError(f"cannot move clock back from {self.now} to {t}")
        self.now = t

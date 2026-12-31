"""Progress lines of a long step: how much of it is done, and about how long the rest takes."""
import re
import time

_SOON = 5       # seconds: before that the pace says little, and a short step needs no estimate


def _left(seconds):
    if seconds < 60:
        return f"about {max(5, round(seconds / 5) * 5)} s left"
    return f"about {round(seconds / 60)} min left"


class Steps:
    """`steps(done)` says "<label> done/total<unit>, about 2 min left": every `every`th time and at the end."""

    def __init__(self, say, label, total, unit="", every=1):
        self.say, self.label, self.total, self.unit, self.every = say, label, total, unit, every
        self.started = time.monotonic()

    def __call__(self, done):
        if done % self.every and done != self.total:
            return
        spent = time.monotonic() - self.started
        left = f", {_left(spent / done * (self.total - done))}" if spent >= _SOON and 0 < done < self.total else ""
        self.say(f"  {self.label} {done}/{self.total}{self.unit}{left}")


def read(line):
    """(done, total) of a progress line, or None."""
    got = re.search(r" (\d+)/(\d+)\b", line)
    return (int(got[1]), int(got[2])) if got and int(got[2]) else None

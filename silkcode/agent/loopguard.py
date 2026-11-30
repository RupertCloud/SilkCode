"""Catch an agent that is stuck repeating itself within one turn.

Two patterns count as stuck, and both require the tool output to repeat too,
so a poller whose output keeps changing (a build log, a test run that is
getting further) is never flagged:

- the same call (tool + arguments) returning the same output 3 times in a row;
- two calls alternating A, B, A, B with each returning what it did before.

Idea adapted from PraisonAI's doom-loop detection (MIT licensed).
"""

from __future__ import annotations

import hashlib

REPEAT_THRESHOLD = 3
OSCILLATION_LENGTH = 4


def _key(name: str, arguments: str, output: str) -> tuple[str, str]:
    call = f"{name}\0{arguments}"
    return call, hashlib.sha256(output.encode("utf-8", "replace")).hexdigest()


class LoopGuard:
    def __init__(self) -> None:
        self.history: list[tuple[str, str]] = []

    def reset(self) -> None:
        self.history.clear()

    def record(self, name: str, arguments: str, output: str) -> str | None:
        """Record one finished tool call. Returns a short description of the
        loop when the latest call completes one, else None."""
        self.history.append(_key(name, arguments, output))
        h = self.history
        if len(h) >= REPEAT_THRESHOLD and len(set(h[-REPEAT_THRESHOLD:])) == 1:
            return f"called {name} with the same arguments {REPEAT_THRESHOLD} times and got the same result"
        if len(h) >= OSCILLATION_LENGTH:
            a, b, c, d = h[-OSCILLATION_LENGTH:]
            if a == c and b == d and a[0] != b[0]:
                return "alternated between the same two tool calls and got the same results"
        return None

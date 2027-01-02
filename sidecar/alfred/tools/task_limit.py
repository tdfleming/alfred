"""Limits on what Alfred does in a website or app for one message from the user."""

from __future__ import annotations

import time

from alfred.tools.registry import Turn, current_turn

MAX_ACTIONS = 30
MAX_TASK_SECONDS = 15 * 60


class TaskLimit:
    """Counts steps, and remembers that the user said no until they write again."""

    def __init__(self, when_ended: str) -> None:
        self._when_ended = when_ended
        self._turn = Turn()
        self._actions = 0
        self._started = 0.0
        self._ended = ""

    def may_act(self) -> str | None:
        """Count a step, or return why Alfred has to stop for now."""
        turn = current_turn.get()
        if turn.id != self._turn.id or not self._started:
            self._ended = ""
            self._turn, self._actions, self._started = turn, 0, time.monotonic()
        if self._ended and self._ended == turn.id:
            return self._when_ended
        self._actions += 1
        if self._actions > MAX_ACTIONS or time.monotonic() - self._started > MAX_TASK_SECONDS:
            return "This is taking many steps. Stop, say how far you got, and ask whether to go on."
        return None

    def end(self) -> None:
        """Stop the task that is running, for which the current turn may not be known."""
        self._ended = self._turn.id

    def user_declined(self) -> None:
        """Stop asking until the user writes again."""
        self._ended = current_turn.get().id

    def waited(self, seconds: float) -> None:
        """Leave out time the user took to decide."""
        self._started += seconds

"""Lightweight in-process notifications for task page refreshes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TaskStateChanged:
    task_id: str
    execution_id: str | None
    status: str
    reason: str


class TaskStateEvents:
    def __init__(self) -> None:
        self._listeners: set[Callable[[TaskStateChanged], None]] = set()

    def subscribe(self, listener: Callable[[TaskStateChanged], None]) -> Callable[[], None]:
        self._listeners.add(listener)

        def unsubscribe() -> None:
            self._listeners.discard(listener)

        return unsubscribe

    def publish(self, event: TaskStateChanged) -> None:
        for listener in tuple(self._listeners):
            listener(event)

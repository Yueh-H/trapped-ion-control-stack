"""Qt thread-pool adapters for synchronous API calls and SSE streams."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from typing import Any

from PyQt6.QtCore import QObject, QRunnable, pyqtSignal, pyqtSlot

from .api_client import SseEvent


class TaskSignals(QObject):
    result = pyqtSignal(object)
    error = pyqtSignal(str)
    finished = pyqtSignal()


class ApiTask(QRunnable):
    def __init__(self, operation: Callable[[], Any]) -> None:
        super().__init__()
        self.operation = operation
        self.signals = TaskSignals()

    @pyqtSlot()
    def run(self) -> None:
        try:
            self.signals.result.emit(self.operation())
        except Exception as exc:  # noqa: BLE001 -- errors cross the GUI boundary as text
            self.signals.error.emit(str(exc))
        finally:
            self.signals.finished.emit()


class StreamSignals(QObject):
    event = pyqtSignal(str, object)
    error = pyqtSignal(str)
    finished = pyqtSignal()


class SseTask(QRunnable):
    def __init__(self, stream: Callable[[threading.Event], Iterable[SseEvent]]) -> None:
        super().__init__()
        self.stream = stream
        self.stop_event = threading.Event()
        self.signals = StreamSignals()

    def stop(self) -> None:
        self.stop_event.set()

    @pyqtSlot()
    def run(self) -> None:
        try:
            for item in self.stream(self.stop_event):
                if self.stop_event.is_set():
                    return
                self.signals.event.emit(item.event, item.data)
        except Exception as exc:  # noqa: BLE001
            if not self.stop_event.is_set():
                self.signals.error.emit(str(exc))
        finally:
            self.signals.finished.emit()


__all__ = ["ApiTask", "SseTask"]

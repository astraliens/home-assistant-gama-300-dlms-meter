"""Objects shared by all platforms of one config entry."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .thresholds import ResolvedThresholds


@dataclass
class GamaRuntimeData:
    hub: Any
    coordinator: Any
    coordinator_diag: Any
    thresholds: ResolvedThresholds
    capabilities: dict[str, Any]
    _listeners: list[Callable[[], None]] = field(default_factory=list, repr=False)
    # Set at the start of unload, so nothing new is scheduled during teardown.
    shutting_down: bool = False

    def add_settings_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Subscribe to threshold changes. Returns the unsubscribe callable."""
        self._listeners.append(callback)

        def _remove() -> None:
            if callback in self._listeners:
                self._listeners.remove(callback)

        return _remove

    def update_thresholds(self, new_thresholds: ResolvedThresholds) -> None:
        """Replace the thresholds and notify the subscribers."""
        self.thresholds = new_thresholds
        for callback in list(self._listeners):
            callback()

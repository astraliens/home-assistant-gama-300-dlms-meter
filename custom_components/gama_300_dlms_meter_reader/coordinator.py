"""Coordinators for live and diagnostic data, one of each per config entry.

All platforms share them, so the meter is polled by a single loop.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

_LOGGER = logging.getLogger(__name__)

class _ReconnectThrottle:
    """Backoff for reconnect attempts during outages, from 5 to 60 seconds.

    claim_attempt() is sync, so both coordinators cannot start a reconnect at once.
    """

    _INITIAL_COOLDOWN = 5.0
    _MAX_COOLDOWN = 60.0

    def __init__(self):
        self._next_attempt = 0.0
        self._cooldown = self._INITIAL_COOLDOWN
        self._in_flight = False

    @property
    def in_flight(self):
        """True while a reconnect job is running."""
        return self._in_flight

    def claim_attempt(self):
        """Reserve a reconnect slot, or return False if still cooling down."""
        if self._in_flight or time.monotonic() < self._next_attempt:
            return False
        self._in_flight = True
        # release() sets the final value.
        self._next_attempt = time.monotonic() + self._cooldown
        return True

    def release(self, success):
        if success:
            self._cooldown = self._INITIAL_COOLDOWN
            self._next_attempt = time.monotonic()
        else:
            self._next_attempt = time.monotonic() + self._cooldown
            self._cooldown = min(self._cooldown * 2, self._MAX_COOLDOWN)
        self._in_flight = False

    def reset(self):
        self._cooldown = self._INITIAL_COOLDOWN
        self._next_attempt = 0.0


def _start_reconnect(hass, hub, throttle):
    """Reconnect in the executor without waiting, so the failure is reported at once.

    The throttle is released only when the job ends, so no second job queues up.
    """
    if not throttle.claim_attempt():
        return

    def _done(job) -> None:
        if job.cancelled():
            throttle.release(False)
            return
        error = job.exception()
        if error is not None:
            _LOGGER.debug("Reconnect attempt failed", exc_info=error)
        throttle.release(error is None)

    try:
        job = hass.async_add_executor_job(hub.reconnect)
    except Exception:
        throttle.release(False)
        _LOGGER.debug("Reconnect attempt could not be started", exc_info=True)
        return
    job.add_done_callback(_done)


def _skip_poll_during_reconnect(coordinator, throttle):
    """Fail at once instead of queuing another thread behind the reconnect.

    A coordinator that was healthy still reads: the reconnect may be for the other one.
    """
    if not coordinator.last_update_success and throttle.in_flight:
        raise UpdateFailed("Reconnect in progress")


class DLMSMeterDataCoordinator(DataUpdateCoordinator):
    """Coordinator for the fast-changing measurement data."""

    def __init__(self, hass, hub, reconnect_throttle, scan_interval, config_entry=None):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name="Meter Data Coordinator",
            update_interval=timedelta(seconds=scan_interval),
        )
        self.hub = hub
        self.hass = hass
        self._reconnect_throttle = reconnect_throttle

    async def _async_update_data(self):
        _skip_poll_during_reconnect(self, self._reconnect_throttle)
        try:
            async with asyncio.timeout(30):
                data = await self.hass.async_add_executor_job(self.hub.read_all_data)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.error("Meter data update failed: %s", err)
            _start_reconnect(self.hass, self.hub, self._reconnect_throttle)
            raise UpdateFailed(err) from err
        else:
            self._reconnect_throttle.reset()
            return data


class DLMSMeterConfigCoordinator(DataUpdateCoordinator):
    """Coordinator for the slow-changing diagnostic data."""

    def __init__(self, hass, hub, reconnect_throttle, diag_scan_interval, config_entry=None):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name="Meter Config Coordinator",
            update_interval=timedelta(seconds=diag_scan_interval),
        )
        self.hub = hub
        self._reconnect_throttle = reconnect_throttle

    async def _async_update_data(self):
        _skip_poll_during_reconnect(self, self._reconnect_throttle)
        try:
            async with asyncio.timeout(20):
                data = await self.hass.async_add_executor_job(self.hub.read_all_config)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.error("Meter config update failed: %s", err)
            _start_reconnect(self.hass, self.hub, self._reconnect_throttle)
            raise UpdateFailed(err) from err
        else:
            self._reconnect_throttle.reset()
            self.hub.update_device_info(data)
            return data

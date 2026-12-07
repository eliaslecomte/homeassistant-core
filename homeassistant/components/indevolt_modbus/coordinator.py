"""Schedule selected register reads and control writes on one device worker."""

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
import logging
import math
from time import monotonic
from typing import Any, override

from indevolt_modbus import IndevoltComponent, IndevoltDevice, Register
from modbus_connection import ModbusError
from modbus_connection.model import UpdateReport

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    DOMAIN,
    FAST_POLL_INTERVAL,
    FAST_POLL_SENSOR,
    INFO_POLL_INTERVAL,
    MESSAGE_SPACING,
    SCAN_INTERVAL,
    SETTINGS_POLL_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)
type IndevoltConfigEntry = ConfigEntry[IndevoltCoordinator]


@dataclass
class ReadGroup:
    """A single contiguous request and its completion-based deadline."""

    reader: IndevoltComponent
    interval: float
    fast: bool = False
    due: float = 0
    failures: int = 0
    successes: int = 0
    errors: int = 0
    last_success: float | None = None
    gaps: deque[float] = field(default_factory=lambda: deque(maxlen=100))
    lateness: deque[float] = field(default_factory=lambda: deque(maxlen=100))


@dataclass
class Job:
    """An explicit read or write requested by an entity or refresh."""

    group: ReadGroup
    done: asyncio.Future[None]
    register: Register | None = None
    value: float = 0
    queued_at: float = field(default_factory=monotonic)


class IndevoltCoordinator(DataUpdateCoordinator[UpdateReport]):
    """Publish each read immediately; serialize reads, writes and readbacks."""

    config_entry: IndevoltConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: IndevoltConfigEntry, device: IndevoltDevice
    ) -> None:
        """Initialize the device scheduler."""
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN)
        self.device = device
        self.regular_interval = SCAN_INTERVAL
        self.fast_sensor = FAST_POLL_SENSOR
        self.fast_interval = FAST_POLL_INTERVAL
        self.settings_interval = SETTINGS_POLL_INTERVAL
        self.info_interval = INFO_POLL_INTERVAL
        self.message_spacing = MESSAGE_SPACING
        self.values: dict[str, Any] = {}
        self.last_success: dict[str, float] = {}
        self.read_durations: deque[float] = deque(maxlen=100)
        self._report = UpdateReport()
        self._groups: list[ReadGroup] = []
        self._contexts: set[str] = set()
        self._writes: deque[Job] = deque()
        self._reads: deque[Job] = deque()
        self._wake = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None
        self._last_fast = False
        self._last_operation_finished: float | None = None
        self._response_estimate = 0.4
        self.disconnect_count = 0
        self.job_queue_waits: deque[float] = deque(maxlen=100)
        self._unsubscribe_disconnect = None

    def value(self, register: Register) -> Any:
        """Return a selected field's most recent decoded value."""
        return self.values.get(register.key)

    def is_fresh(self, register: Register) -> bool:
        """Reject cached values that have missed several polling opportunities."""
        interval = self.poll_interval(register)
        budget = max(3 * interval, 4 * (self.message_spacing + 2))
        return monotonic() - self.last_success.get(register.key, -math.inf) <= budget

    def poll_interval(self, register: Register) -> int:
        """Return the polling tier for a register."""
        if register.key == self.fast_sensor:
            return self.fast_interval
        if register.group == "Info":
            return self.info_interval
        # The writable device clock is telemetry, not a slowly changing setting.
        if register.group in {"Settings", "Mode"} and register.address not in {
            1132,
            1133,
            1134,
        }:
            return self.settings_interval
        return self.regular_interval

    def async_start(self) -> None:
        """Start after enabled entities have registered their field contexts."""
        subscribe = getattr(self.device.modbus_unit, "on_connection_lost", None)
        if subscribe is not None:
            self._unsubscribe_disconnect = subscribe(self._connection_lost)
        self._worker = self.config_entry.async_create_background_task(
            self.hass, self._run(), f"{DOMAIN} polling", eager_start=False
        )

    @callback
    @override
    def async_add_listener(
        self, update_callback: CALLBACK_TYPE, context: Any = None
    ) -> Callable[[], None]:
        """Wake the scheduler when the enabled fields change."""
        unsubscribe = super().async_add_listener(update_callback, context)
        self._wake.set()

        @callback
        def remove_listener() -> None:
            unsubscribe()
            self._wake.set()

        return remove_listener

    def _connection_lost(self) -> None:
        self.disconnect_count += 1

    def _pacing_remaining(self, now: float) -> float:
        if self._last_operation_finished is None:
            return self.message_spacing
        return max(0.0, self.message_spacing - (now - self._last_operation_finished))

    def _fast_start(self, group: ReadGroup) -> float:
        # Reserve the dispatch slot; the transport still enforces minimum pacing.
        return group.due if group.failures else group.due - self._response_estimate

    def _regular_fits(self, fast: ReadGroup, now: float) -> bool:
        # A regular response, the next pacing gap, then the selected fast response.
        finish = (
            now
            + self._pacing_remaining(now)
            + self._response_estimate
            + self.message_spacing
            + self._response_estimate
        )
        return finish <= fast.due

    def _sync_groups(self) -> None:
        contexts = set(self.async_contexts())
        if contexts == self._contexts:
            return
        self._contexts = contexts
        tiers: dict[int, set[str]] = {
            interval: set()
            for interval in (
                self.fast_interval,
                self.regular_interval,
                self.settings_interval,
                self.info_interval,
            )
        }
        for register in self.device.registers:
            if register.key in contexts:
                tiers[self.poll_interval(register)].add(register.key)
        previous = {tuple(g.reader.resolved_fields): g for g in self._groups}
        groups = []
        for interval, keys in tiers.items():
            for reader in self.device.read_groups(keys):
                identity = tuple(reader.resolved_fields)
                groups.append(
                    previous.get(identity)
                    or ReadGroup(reader, interval, interval == self.fast_interval)
                )
        self._groups = groups

    @override
    async def _async_update_data(self) -> UpdateReport:
        try:
            await self.device.async_ensure_setup()
        except (ModbusError, ValueError) as err:
            raise UpdateFailed(str(err)) from err
        if self._worker is not None:
            if self._shutdown_requested or self._worker.done():
                raise UpdateFailed("Device polling has stopped")
            self._sync_groups()
            futures = []
            for group in self._groups:
                done = self.hass.loop.create_future()
                self._reads.append(Job(group, done))
                futures.append(done)
            self._wake.set()
            await asyncio.gather(*futures)
        return self._report

    async def async_write(self, register: Register, value: float) -> None:
        """Prioritize a write and read back only its field, without replaying writes."""
        if self._shutdown_requested or self._worker is None or self._worker.done():
            raise UpdateFailed("Device polling has stopped")
        (reader,) = self.device.read_groups([register.key])
        done = self.hass.loop.create_future()
        self._writes.append(
            Job(ReadGroup(reader, self.poll_interval(register)), done, register, value)
        )
        self._wake.set()
        await done

    async def _read(
        self, group: ReadGroup, *, scheduled: bool = True
    ) -> ModbusError | None:
        keys = set(group.reader.resolved_fields)
        start = monotonic()
        expected_pacing = self._pacing_remaining(start)
        deadline = group.due
        error = None
        try:
            await group.reader.async_update(notify=False)
        except (ModbusError, ValueError) as err:
            error = err if isinstance(err, ModbusError) else ModbusError(str(err))
            self._report.updated.difference_update(keys)
            self._report.failed.update(dict.fromkeys(keys, error))
        else:
            for key in keys:
                self.values[key] = getattr(group.reader, key)
                self.last_success[key] = monotonic()
                self._report.failed.pop(key, None)
            self._report.updated.update(keys)
            now = monotonic()
            if group.last_success is not None:
                group.gaps.append(now - group.last_success)
            group.last_success = now
            group.successes += 1
        finally:
            finished = monotonic()
            duration = finished - start
            self._last_operation_finished = finished
            if deadline and group.fast:
                group.lateness.append(max(0.0, finished - deadline))
            if error:
                group.errors += 1
            else:
                # This residual is a scheduling estimate, NOT measured wire latency.
                residual = max(0.05, min(2.0, duration - expected_pacing))
                self._response_estimate = 0.8 * self._response_estimate + 0.2 * residual
            self.read_durations.append(duration)
            group.failures = min(group.failures + 1, 6) if error else 0
            retry_interval = (
                max(group.interval, min(300, 5 * 2 ** (group.failures - 1)))
                if error
                else group.interval
            )
            if group.fast and not error:
                # Keep cadence anchored; skip missed slots without catch-up bursts.
                target = (
                    deadline + group.interval if deadline else finished + group.interval
                )
                if not scheduled and deadline > finished:
                    target = deadline
                earliest = finished + self.message_spacing + self._response_estimate
                if target <= earliest:
                    target += (
                        int((earliest - target) // group.interval) + 1
                    ) * group.interval
                group.due = target
            else:
                group.due = finished + retry_interval
            _LOGGER.debug(
                "Read %s took %.3fs including pacing/recovery; success=%s",
                sorted(keys),
                duration,
                error is None,
            )
        self.async_set_updated_data(self._report)
        return error

    async def _run(self) -> None:
        active: Job | None = None
        try:
            while not self._shutdown_requested:
                self._wake.clear()
                self._sync_groups()
                # At least one regular request gets a turn between fast reads.
                now = monotonic()
                automatic = (
                    not self.config_entry.pref_disable_polling
                    and not self.hass.is_stopping
                )
                due = [
                    g for g in self._groups if automatic and not g.fast and g.due <= now
                ]
                fast = next((g for g in self._groups if automatic and g.fast), None)
                fast_ready = fast is not None and self._fast_start(fast) <= now
                regular = min(
                    (g for g in due if not g.fast), key=lambda g: g.due, default=None
                )
                if self._writes:
                    active = self._writes.popleft()
                elif (
                    fast is not None
                    and fast_ready
                    and (not self._last_fast or (regular is None and not self._reads))
                ):
                    await self._read(fast)
                    self._last_fast = True
                    continue
                elif self._reads and (
                    fast is None
                    or self._last_fast
                    or fast.failures
                    or self._regular_fits(fast, now)
                ):
                    active = self._reads.popleft()
                elif regular is not None and (
                    fast is None
                    or self._last_fast
                    or fast.failures
                    or self._regular_fits(fast, now)
                ):
                    await self._read(regular)
                    self._last_fast = False
                    continue
                else:
                    # Overdue regular groups may be intentionally held for fast.
                    deadlines = [
                        g.due
                        for g in self._groups
                        if automatic and not g.fast and g.due > now
                    ]
                    if fast is not None:
                        deadlines.append(self._fast_start(fast))
                    delay = max(0.001, min(deadlines) - now) if deadlines else None
                    try:
                        async with asyncio.timeout(delay):
                            await self._wake.wait()
                    except TimeoutError:
                        pass
                    continue
                if active.done.cancelled():
                    active = None
                    continue
                self.job_queue_waits.append(monotonic() - active.queued_at)
                try:
                    if active.register is not None:
                        try:
                            await self.device.async_write(active.register, active.value)
                        finally:
                            self._last_operation_finished = monotonic()
                    error = await self._read(active.group, scheduled=False)
                    if error is not None and active.register is not None:
                        raise error
                except (ModbusError, ValueError, AttributeError) as err:
                    if not active.done.done():
                        active.done.set_exception(err)
                else:
                    if not active.done.done():
                        active.done.set_result(None)
                self._last_fast = active.group.fast
                active = None
        finally:
            if self._unsubscribe_disconnect is not None:
                self._unsubscribe_disconnect()
                self._unsubscribe_disconnect = None
            for job in (*self._writes, *self._reads, *((active,) if active else ())):
                if not job.done.done():
                    job.done.cancel()
            self._writes.clear()
            self._reads.clear()

    @override
    async def async_shutdown(self) -> None:
        """Stop the worker before the integration releases its connection."""
        if self._unsubscribe_disconnect is not None:
            self._unsubscribe_disconnect()
            self._unsubscribe_disconnect = None
        await super().async_shutdown()
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None

    def polling_diagnostics(self) -> dict[str, Any]:
        """Return scheduling statistics without register values."""
        return {
            "regular_interval": self.regular_interval,
            "settings_interval": self.settings_interval,
            "info_interval": self.info_interval,
            "fast_poll_interval": self.fast_interval,
            "fast_poll_sensor": self.fast_sensor,
            "message_spacing": self.message_spacing,
            "read_duration_seconds_including_pacing": list(self.read_durations),
            "disconnect_count_since_start": self.disconnect_count,
            "selected_group_count": len(self._groups),
            "explicit_job_queue_wait_seconds": list(self.job_queue_waits),
            "pending_writes": len(self._writes),
            "pending_refresh_reads": len(self._reads),
            "response_estimate_seconds_not_wire": self._response_estimate,
            "groups": [
                {
                    "fields": sorted(group.reader.resolved_fields),
                    "fast": group.fast,
                    "interval": group.interval,
                    "successes": group.successes,
                    "failures": group.errors,
                    "successful_poll_gaps_seconds": list(group.gaps),
                    "completion_lateness_seconds": list(group.lateness),
                }
                for group in self._groups
            ],
            "age_seconds": {
                key: round(monotonic() - timestamp, 3)
                for key, timestamp in self.last_success.items()
            },
        }

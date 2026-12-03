"""Run OmniBreeze entity commands without blocking Home Assistant."""

import asyncio
import logging
import time
from dataclasses import replace
from weakref import WeakValueDictionary

from homeassistant.exceptions import HomeAssistantError

from .api import COMMAND_TIMEOUT, OmniBreezeCommandError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_send_command(entity, action: str, *, mute: bool = False) -> None:
    """Serialize commands across platforms and keep the lock until I/O ends."""
    start = time.monotonic()
    deadline = start + COMMAND_TIMEOUT
    device_key = entity.device_key
    locks = entity.hass.data.setdefault(f"{DOMAIN}_command_locks", WeakValueDictionary())
    lock = locks.setdefault(device_key, asyncio.Lock())

    async def run_command() -> OmniBreezeCommandError | None:
        async with lock:
            if time.monotonic() >= deadline:
                return OmniBreezeCommandError(f"OmniBreeze {action} timed out waiting for the fan")

            try:
                reported = await entity.hass.async_add_executor_job(
                    entity.api.send_action, entity.device, action, deadline, mute
                )
            except OmniBreezeCommandError as exc:
                return exc

            # Merge into the current coordinator snapshot, which may have
            # changed while the executor was waiting for device state.
            data = entity.coordinator.data.copy()
            if device_key in data:
                device = data[device_key]
                data[device_key] = replace(device, state={**(device.state or {}), **reported})
                entity.coordinator.async_set_updated_data(data)
            return None

    job = entity.hass.async_create_task(run_command())
    try:
        async with asyncio.timeout(COMMAND_TIMEOUT):
            failure = await asyncio.shield(job)
    except TimeoutError:
        _LOGGER.debug(
            "Command %s for %s reached its deadline in %.2fs",
            action, entity.entity_id, time.monotonic() - start,
        )
        raise HomeAssistantError(f"OmniBreeze {action} timed out for {entity.entity_id}") from None

    if failure:
        raise HomeAssistantError(f"{failure} ({entity.entity_id})") from None

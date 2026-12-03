"""Test the Home Assistant command entry points and per-device queue."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import PropertyMock, patch

from homeassistant.exceptions import HomeAssistantError
import voluptuous as vol

from custom_components.omnibreeze import command
from custom_components.omnibreeze.api import OmniBreezeCommandError, OmniBreezeDevice
from custom_components.omnibreeze.config_flow import OmniBreezeOptionsFlow
from custom_components.omnibreeze.const import CONF_COMMAND_ATTEMPTS
from custom_components.omnibreeze.fan import OmniBreezeFan
from custom_components.omnibreeze.switch import OmniBreezeSoundSwitch


class MockHomeAssistant:
    def __init__(self, send_action):
        self.data = {}
        self.async_add_executor_job = send_action

    async_create_task = staticmethod(asyncio.create_task)


class MockCoordinator:
    def __init__(self):
        self.data = {
            key: OmniBreezeDevice(key, f"Fan {key}", "product", state={"power": "on"})
            for key in ("a", "b")
        }

    def async_set_updated_data(self, data):
        self.data = data


class EntityTests(unittest.IsolatedAsyncioTestCase):
    def entities(self, send_action):
        hass = MockHomeAssistant(send_action)
        coordinator = MockCoordinator()
        api = SimpleNamespace(send_action=object())
        fan_a = OmniBreezeFan(coordinator, api, "a", 3)
        fan_b = OmniBreezeFan(coordinator, api, "b", 3)
        sound_a = OmniBreezeSoundSwitch(coordinator, api, "a")
        for index, entity in enumerate((fan_a, fan_b, sound_a)):
            entity.hass = hass
            entity.entity_id = f"test.entity_{index}"
        return fan_a, fan_b, sound_a

    async def test_same_device_is_serialized_across_platforms_other_fan_runs(self):
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def execute(_, device, action, deadline, mute):
            calls.append((device.device_key, action))
            if device.device_key == "a" and action == "off":
                started.set()
                await release.wait()
                return {"power": "off"}
            return {"sound": "off"} if action == "sound_off" else {"power": "on"}

        fan_a, fan_b, sound_a = self.entities(execute)
        first = asyncio.create_task(fan_a.async_turn_off())
        await asyncio.wait_for(started.wait(), 1)
        second = asyncio.create_task(sound_a.async_turn_off())
        try:
            # Fan A is blocked at its mocked network call. Fan B can finish.
            await asyncio.wait_for(fan_b.async_turn_on(), 1)
            self.assertEqual(calls, [("a", "off"), ("b", "on")])
        finally:
            release.set()
            await asyncio.gather(first, second)
        self.assertEqual(calls, [("a", "off"), ("b", "on"), ("a", "sound_off")])
        self.assertFalse(fan_a.is_on)
        self.assertFalse(sound_a.is_on)
        self.assertTrue(fan_b.is_on)

    async def test_requested_commands_are_not_skipped_on_stale_entity_state(self):
        calls = []

        async def execute(_, device, action, deadline, mute):
            calls.append(action)
            return {"power": "on"} if action == "on" else {"oscillation": "on"}

        fan, _, _ = self.entities(execute)
        self.assertTrue(fan.is_on)
        await fan.async_turn_on()
        fan.device.state["power"] = "off"
        await fan.async_oscillate(True)
        self.assertEqual(calls, ["on", "osc_on"])

    async def test_failure_becomes_home_assistant_service_error(self):
        async def execute(*args):
            raise OmniBreezeCommandError("OmniBreeze could not confirm off after 3 attempt(s)")

        fan, _, _ = self.entities(execute)
        with self.assertRaisesRegex(HomeAssistantError, "could not confirm off"):
            await fan.async_turn_off()
        self.assertTrue(fan.is_on)

    async def test_deadline_keeps_device_locked_until_inflight_worker_exits(self):
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def execute(_, device, action, deadline, mute):
            calls.append(action)
            if action == "off":
                started.set()
                await release.wait()
                raise OmniBreezeCommandError("executor reached deadline")
            return {"power": "on"}

        fan, _, _ = self.entities(execute)
        with patch.object(command, "COMMAND_TIMEOUT", 0.1):
            first = asyncio.create_task(fan.async_turn_off())
            await asyncio.wait_for(started.wait(), 1)
            with self.assertRaisesRegex(HomeAssistantError, "timed out"):
                await first
        second = asyncio.create_task(fan.async_turn_on())
        try:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(calls, ["off"])
        finally:
            release.set()
            await asyncio.wait_for(second, 1)
        self.assertEqual(calls, ["off", "on"])

    async def test_options_default_and_existing_value_and_validate_bounds(self):
        flow = OmniBreezeOptionsFlow()
        for saved, expected in (({}, 10), ({CONF_COMMAND_ATTEMPTS: 4}, 4)):
            with patch.object(
                OmniBreezeOptionsFlow, "config_entry", new_callable=PropertyMock,
                return_value=SimpleNamespace(data={}, options=saved),
            ):
                form = await flow.async_step_init()
            schema = form["data_schema"]
            self.assertEqual(schema({})[CONF_COMMAND_ATTEMPTS], expected)
            self.assertEqual(schema({CONF_COMMAND_ATTEMPTS: "1"})[CONF_COMMAND_ATTEMPTS], 1)
            for invalid in (0, 11, "bad"):
                with self.assertRaises(vol.Invalid):
                    schema({CONF_COMMAND_ATTEMPTS: invalid})

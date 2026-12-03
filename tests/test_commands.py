"""Exercise command confirmation with a mocked MQTT broker and REST endpoint."""

from collections import deque
import time
import unittest
from unittest.mock import patch

import httpx
import websocket

from custom_components.omnibreeze import api


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    time = staticmethod(time.time)


class FakeSocket:
    def __init__(self, clock, reply=None, connack=b"\x20\x02\x00\x00"):
        self.clock = clock
        self.reply = reply or (lambda packet_id: [b"\x40\x02" + packet_id])
        self.incoming = deque([connack])
        self.sent = []
        self.closed = False

    def settimeout(self, timeout):
        self.timeout = timeout

    def send_binary(self, data):
        self.sent.append(data)
        if data[0] == 0x32:
            # These test topics fit in a single remaining-length byte.
            topic_length = int.from_bytes(data[2:4], "big")
            id_start = 4 + topic_length
            self.incoming.extend(self.reply(data[id_start : id_start + 2]))

    def recv(self):
        if self.incoming:
            response = self.incoming.popleft()
            if isinstance(response, tuple):
                delay, response = response
                self.clock.sleep(delay)
            return response
        self.clock.sleep(self.timeout)
        raise websocket.WebSocketTimeoutException("mock read timeout")

    def shutdown(self):
        self.closed = True

    @property
    def publishes(self):
        return [packet for packet in self.sent if packet[0] >> 4 == 3]


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.client = api.OmniBreezeApi("user@example.com", "private-password", "domain", "private-secret")
        self.client.access_token = "private-token"
        self.client.uid = "1234"
        self.client.expiration_time = int(time.time()) + 3600
        self.device = api.OmniBreezeDevice("testfan", "Test fan", "testproduct", state={"power": "on"})
        self.reports = deque([{"switch": "1"}])
        self.login_responses = deque()
        self.requests = []
        self.sockets = []
        self.replies = deque()
        self.mqtt_connect = self.enterContext(
            patch.object(api.websocket, "create_connection", side_effect=self.connect)
        )
        self.enterContext(patch.object(api, "time", self.clock))
        http_client = httpx.Client
        self.enterContext(
            patch.object(
                api.httpx, "Client",
                side_effect=lambda **kwargs: http_client(
                    **kwargs, transport=httpx.MockTransport(self.handle_report)
                ),
            )
        )

    def connect(self, *args, **kwargs):
        socket = self.replies.popleft() if self.replies else FakeSocket(self.clock)
        self.sockets.append(socket)
        return socket

    def handle_report(self, request):
        if request.method == "POST":
            return self.login_responses.popleft()
        self.requests.append(request)
        attrs = self.reports.popleft() if len(self.reports) > 1 else self.reports[0]
        if isinstance(attrs, httpx.Response):
            return attrs
        return httpx.Response(
            200,
            json={
                "code": 200,
                "data": {
                    "customizeTslInfo": [
                        {"resourceCode": key, "resourceValce": value}
                        for key, value in attrs.items()
                    ]
                },
            },
        )

    def send(self, action="on", timeout=api.COMMAND_TIMEOUT):
        return self.client.send_action(self.device, action, self.clock.now + timeout)

    def test_matching_ack_and_fresh_report_stop_after_first_attempt(self):
        self.assertEqual(self.send(), {"power": "on"})
        self.assertEqual(self.mqtt_connect.call_count, 1)
        self.assertTrue(self.sockets[0].closed)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].url.params["dk"], self.device.device_key)
        self.assertEqual(self.requests[0].headers["cache-control"], "no-cache")
        self.assertIn(b"/bus", self.sockets[0].publishes[0])
        self.assertEqual(self.sockets[0].publishes[0][0], 0x32)

    def test_missing_ack_retries_without_accepting_cached_matching_state(self):
        self.replies.append(FakeSocket(self.clock, reply=lambda _: []))
        self.assertEqual(self.send(), {"power": "on"})
        self.assertEqual(self.mqtt_connect.call_count, 2)
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(all(socket.closed for socket in self.sockets))

    def test_unrelated_publish_and_wrong_or_malformed_ack_cannot_confirm(self):
        def unrelated(packet_id):
            wrong_id = (int.from_bytes(packet_id, "big") % 65535 + 1).to_bytes(2, "big")
            return [
                b"\x31\x06\x00\x03ack\x01",
                b"\x40\x02" + wrong_id,
                b"\x40\x03" + packet_id + b"\x00",
                b"\x41\x02" + packet_id,
            ]

        self.client.command_attempts = 1
        self.replies.append(FakeSocket(self.clock, reply=unrelated))
        with self.assertRaisesRegex(api.OmniBreezeCommandError, "MQTT acknowledgment timed out"):
            self.send()
        self.assertFalse(self.requests)

    def test_fragmented_ack_with_interleaved_traffic_is_recognized(self):
        self.replies.append(
            FakeSocket(self.clock, reply=lambda packet_id: [b"\xd0\x00\x40", b"\x02" + packet_id])
        )
        self.assertEqual(self.send(), {"power": "on"})
        self.assertEqual(self.mqtt_connect.call_count, 1)

    def test_delayed_ack_is_accepted_within_its_window(self):
        self.replies.append(FakeSocket(self.clock, reply=lambda packet_id: [(1.0, b"\x40\x02" + packet_id)]))
        self.assertEqual(self.send(), {"power": "on"})
        self.assertEqual(self.mqtt_connect.call_count, 1)

    def test_ack_received_after_deadline_cannot_confirm(self):
        self.replies.append(FakeSocket(self.clock, reply=lambda packet_id: [(1.0, b"\x40\x02" + packet_id)]))
        with self.assertRaisesRegex(api.OmniBreezeCommandError, "MQTT acknowledgment timed out"):
            self.send(timeout=0.5)
        self.assertFalse(self.requests)

    def test_acknowledged_but_stale_report_retries_to_confirm_change(self):
        self.reports = deque([{"switch": "0"}] * 12 + [{"switch": "1"}])
        self.assertEqual(self.send(), {"power": "on"})
        self.assertEqual(self.mqtt_connect.call_count, 2)
        self.assertEqual(len(self.requests), 13)

    def test_delayed_report_is_polled_without_republishing(self):
        self.reports = deque([{"switch": "0"}, {"switch": "0"}, {"switch": "1"}])
        self.assertEqual(self.send(), {"power": "on"})
        self.assertEqual(self.mqtt_connect.call_count, 1)
        self.assertEqual(len(self.requests), 3)

    def test_missing_or_invalid_property_cannot_confirm_off_or_zero(self):
        self.client.command_attempts = 1
        for action in ("off", "display_off", "mode_normal", "countdown_cancel"):
            with self.subTest(action=action):
                self.reports = deque([{"switch": "unknown", "working_mode": False}])
                with self.assertRaisesRegex(api.OmniBreezeCommandError, "state verification timed out"):
                    self.send(action)

    def test_command_report_mappings(self):
        cases = [
            ("off", {"switch": False}, {"power": "off"}),
            ("osc_on", {"swing_wind": True}, {"oscillation": "on"}),
            ("osc_off", {"swing_wind": "off"}, {"oscillation": "off"}),
            ("sound_on", {"sound": 1}, {"sound": "on"}),
            ("sound_off", {"sound": 0}, {"sound": "off"}),
            ("display_on", {"screen_display": "on"}, {"light": "on"}),
            ("display_off", {"screen_display": 0}, {"light": "off"}),
            ("mode_sleep", {"working_mode": "2"}, {"mode": 2}),
            ("countdown_cancel", {"countdown": "0"}, {"countdown": 0}),
            ("countdown_12h", {"countdown": 12}, {"countdown": 12}),
        ]
        for action, report, expected in cases:
            with self.subTest(action=action):
                self.reports = deque([report])
                self.assertEqual(self.send(action), expected)

    def test_set_speed_publishes_speed_before_power_and_verifies_both(self):
        self.reports = deque([{"wind_speed": 3, "switch": 0}, {"wind_speed": 3, "switch": 1}])
        self.assertEqual(self.send("speed:3"), {"speed": 3, "power": "on"})
        speed, power = self.sockets[0].publishes
        self.assertEqual(speed[-4:], b"\x00\x1a\x00\x03")
        self.assertEqual(power[-2:], b"\x00\x09")
        self.assertEqual(len(self.requests), 2)

    def test_connection_failure_is_retried(self):
        self.mqtt_connect.side_effect = [OSError("connection refused"), FakeSocket(self.clock)]
        self.assertEqual(self.send(), {"power": "on"})
        self.assertEqual(self.mqtt_connect.call_count, 2)

    def test_authentication_failure_is_retried_before_publishing(self):
        self.client.expiration_time = 0
        self.login_responses.extend([
            httpx.Response(503),
            httpx.Response(200, json={
                "code": 200,
                "data": {"accessToken": {
                    "token": "mock-refreshed-token",
                    "expirationTime": int(time.time()) + 3600,
                }},
            }),
        ])
        self.assertEqual(self.send(), {"power": "on"})
        self.assertEqual(self.mqtt_connect.call_count, 1)
        self.assertFalse(self.login_responses)

    def test_state_read_failure_after_ack_is_retried(self):
        self.reports = deque([httpx.Response(503), {"switch": 1}])
        self.assertEqual(self.send(), {"power": "on"})
        self.assertEqual(self.mqtt_connect.call_count, 2)

    def test_optional_mute_failure_does_not_fail_confirmed_power_on(self):
        self.reports = deque([{"switch": "1", "sound": "1"}])
        self.mqtt_connect.side_effect = [FakeSocket(self.clock), OSError("connection refused")]
        self.client.command_attempts = 1
        self.assertEqual(
            self.client.send_action(self.device, "on", self.clock.now + api.COMMAND_TIMEOUT, mute=True),
            {"power": "on"},
        )
        self.assertEqual(self.mqtt_connect.call_count, 2)

    def test_rejected_connack_never_publishes(self):
        self.replies.append(FakeSocket(self.clock, connack=b"\x20\x02\x00\x05"))
        self.assertEqual(self.send(), {"power": "on"})
        self.assertFalse(self.sockets[0].publishes)
        self.assertEqual(self.mqtt_connect.call_count, 2)

    def test_default_stops_after_ten_attempts(self):
        self.mqtt_connect.side_effect = OSError("connection refused")
        with self.assertRaisesRegex(api.OmniBreezeCommandError, "after 10 attempt"):
            self.send()
        self.assertEqual(self.mqtt_connect.call_count, 10)

    def test_configured_limit_exhaustion_and_sanitized_logs(self):
        self.client.command_attempts = 3
        self.mqtt_connect.side_effect = OSError("private-token private-secret private-password")
        with self.assertLogs(api.__name__, "DEBUG") as logs:
            with self.assertRaisesRegex(api.OmniBreezeCommandError, "after 3 attempt") as error:
                self.send()
        self.assertEqual(self.mqtt_connect.call_count, 3)
        self.assertNotIn("private-", str(error.exception) + "\n".join(logs.output))

    def test_command_deadline_stops_retries_before_attempt_limit(self):
        self.replies.append(FakeSocket(self.clock, reply=lambda _: []))
        with self.assertRaisesRegex(api.OmniBreezeCommandError, "after 1 attempt"):
            self.send(timeout=0.6)
        self.assertAlmostEqual(self.clock.now, 100.6)
        self.assertEqual(self.mqtt_connect.call_count, 1)

from __future__ import annotations

import base64
import hashlib
import json
import logging
import random
import secrets
import ssl
import string
import time
from dataclasses import dataclass
from threading import Lock
from typing import Any

import httpx
import websocket
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from .const import API_BASE, DEFAULT_COMMAND_ATTEMPTS, MAX_COMMAND_ATTEMPTS, MQTT_URL

_LOGGER = logging.getLogger(__name__)

COMMAND_TIMEOUT = 35.0
AUTH_TIMEOUT = 4.0
MQTT_TIMEOUT = 1.75
VERIFY_TIMEOUT = 1.5
VERIFY_INTERVAL = 0.2
MAX_RETRY_DELAY = 0.35
MUTE_TIMEOUT = 2.5

REPORT_PROPERTIES = {
    "power": "switch",
    "speed": "wind_speed",
    "oscillation": "swing_wind",
    "sound": "sound",
    "light": "screen_display",
    "countdown": "countdown",
    "mode": "working_mode",
}
CONTROL_PROPERTIES = {
    0x0008: ("power", "off"),
    0x0009: ("power", "on"),
    0x0012: ("mode", None),
    0x001A: ("speed", None),
    0x0028: ("oscillation", "off"),
    0x0029: ("oscillation", "on"),
    0x0068: ("sound", "off"),
    0x0069: ("sound", "on"),
    0x0078: ("light", "off"),
    0x0079: ("light", "on"),
    0x00B2: ("countdown", None),
}


ACTIONS = {
    "on": (0x0009, None),
    "off": (0x0008, None),
    "sound_on": (0x0069, None),
    "sound_off": (0x0068, None),
    "osc_on": (0x0029, None),
    "osc_off": (0x0028, None),
    "mode_normal": (0x0012, 0),
    "mode_natural": (0x0012, 1),
    "mode_sleep": (0x0012, 2),
    "mode_auto": (0x0012, 3),
    "display_off": (0x0078, None),
    "display_on": (0x0079, None),
    "countdown_cancel": (0x00B2, 0),
    "countdown_1h": (0x00B2, 1),
    "countdown_2h": (0x00B2, 2),
    "countdown_3h": (0x00B2, 3),
    "countdown_4h": (0x00B2, 4),
    "countdown_5h": (0x00B2, 5),
    "countdown_6h": (0x00B2, 6),
    "countdown_7h": (0x00B2, 7),
    "countdown_8h": (0x00B2, 8),
    "countdown_9h": (0x00B2, 9),
    "countdown_10h": (0x00B2, 10),
    "countdown_11h": (0x00B2, 11),
    "countdown_12h": (0x00B2, 12),
}


@dataclass
class OmniBreezeDevice:
    device_key: str
    name: str
    product_key: str
    product_name: str | None = None
    online: bool = False
    state: dict[str, Any] | None = None


class OmniBreezeApiError(Exception):
    pass


class OmniBreezeCommandError(OmniBreezeApiError):
    """A command could not be confirmed within its retry budget."""


def remaining_time(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("deadline reached")
    return remaining


class OmniBreezeApi:
    def __init__(
        self,
        email: str,
        password: str,
        user_domain: str,
        user_domain_secret: str,
        command_attempts: int = DEFAULT_COMMAND_ATTEMPTS,
    ) -> None:
        self.email = email
        self.password = password
        self.user_domain = user_domain
        self.user_domain_secret = user_domain_secret
        self.command_attempts = max(1, min(command_attempts, MAX_COMMAND_ATTEMPTS))
        self._auth_lock = Lock()

        self.access_token: str | None = None
        self.expiration_time: int = 0
        self.uid: str | None = None
        self.fid: str | None = None
        self.devices: dict[str, OmniBreezeDevice] = {}

    def generate_login_random(self) -> str:
        chars = string.digits + string.ascii_uppercase[:25] + string.ascii_lowercase[:25]
        return "".join(random.SystemRandom().choice(chars) for _ in range(16))

    def md5_upper(self, text: str) -> str:
        return hashlib.md5(text.encode("utf-8")).hexdigest().upper()

    def sha256_lower(self, text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def encrypt_password(self, password: str, random_value: str) -> str:
        key_source = self.md5_upper(random_value)[8:24]
        iv = key_source[8:16] + key_source[0:8]

        cipher = AES.new(
            key_source.encode("utf-8"),
            AES.MODE_CBC,
            iv.encode("utf-8"),
        )

        encrypted = cipher.encrypt(pad(password.encode("utf-8"), AES.block_size))
        return base64.b64encode(encrypted).decode("utf-8")

    def jwt_payload(self, token: str) -> dict[str, Any]:
        if token.startswith("Bearer "):
            token = token.split(" ", 1)[1]

        try:
            middle = token.split(".")[1]
            middle += "=" * (-len(middle) % 4)
            return json.loads(base64.urlsafe_b64decode(middle.encode()).decode())
        except Exception:
            return {}

    def login_payload(self) -> dict[str, str]:
        random_value = self.generate_login_random()
        encrypted_pwd = self.encrypt_password(self.password, random_value)

        signature = self.sha256_lower(
            self.email + encrypted_pwd + random_value + self.user_domain_secret
        )

        return {
            "email": self.email,
            "pwd": encrypted_pwd,
            "random": random_value,
            "signature": signature,
            "userDomain": self.user_domain,
        }

    def headers(self, auth: bool = True) -> dict[str, str]:
        headers = {
            "appsystemtype": "ios",
            "appid": "584",
            "accept": "application/json",
            "appversion": "3.6.0",
            "accept-language": "en-US;q=1",
            "user-agent": "Landbook/3.6.0 (iPhone; iOS 26.1; Scale/3.00)",
            "x-q-language": "EN",
            "app-info": "[iPhone][26.1]",
        }

        if auth:
            headers["authorization"] = self.get_auth_header()

        return headers

    def login(self, timeout: float = 20) -> None:
        url = f"{API_BASE}/v2/enduser/enduserapi/emailPwdLogin"

        headers = self.headers(auth=False)
        headers["content-type"] = "application/x-www-form-urlencoded"

        with httpx.Client(http2=True, timeout=timeout) as client:
            r = client.post(url, headers=headers, data=self.login_payload())
            r.raise_for_status()
            data = r.json()

        if not isinstance(data, dict) or data.get("code") != 200:
            raise OmniBreezeApiError("Login failed")

        try:
            token_data = data["data"]["accessToken"]
            token = token_data["token"]
            expiration_time = int(token_data["expirationTime"])
        except (KeyError, TypeError, ValueError):
            raise OmniBreezeApiError("Invalid login response") from None
        if not isinstance(token, str) or not token:
            raise OmniBreezeApiError("Invalid login response")

        uid = self.jwt_payload(token).get("uid")
        if uid:
            self.uid = uid
        self.access_token = token
        self.expiration_time = expiration_time

    def get_auth_header(self, timeout: float = 20) -> str:
        if self.access_token and int(time.time()) <= self.expiration_time - 300:
            return self.access_token

        # A refresh by one fan can also supply the token for another.
        deadline = time.monotonic() + timeout
        if not self._auth_lock.acquire(timeout=remaining_time(deadline)):
            raise TimeoutError("authentication timed out")
        try:
            if not self.access_token or int(time.time()) > self.expiration_time - 300:
                self.login(remaining_time(deadline))
            if not self.access_token:
                raise OmniBreezeApiError("No access token after login")
            return self.access_token
        finally:
            self._auth_lock.release()

    def find_first_string_key(self, obj: Any, keys: list[str]) -> str | None:
        if isinstance(obj, dict):
            for key in keys:
                value = obj.get(key)
                if isinstance(value, str) and value:
                    return value

            for value in obj.values():
                found = self.find_first_string_key(value, keys)
                if found:
                    return found

        elif isinstance(obj, list):
            for item in obj:
                found = self.find_first_string_key(item, keys)
                if found:
                    return found

        return None

    def get_fid(self) -> str:
        if self.fid:
            return self.fid

        endpoints = [
            "/v2/family/enduserapi/getCurrentFamily",
            "/v2/family/enduserapi/getFamilyList",
        ]

        with httpx.Client(http2=True, timeout=15) as client:
            for endpoint in endpoints:
                r = client.get(f"{API_BASE}{endpoint}", headers=self.headers())
                r.raise_for_status()
                data = r.json()

                if data.get("code") != 200:
                    continue

                fid = self.find_first_string_key(data, ["fid", "familyId", "familyID"])
                if fid:
                    self.fid = fid
                    return fid

        raise OmniBreezeApiError("Could not autodetect family ID")

    def get_devices(self) -> list[OmniBreezeDevice]:
        params = {
            "fid": self.get_fid(),
            "isGroupDeviceShow": "1",
            "page": "1",
            "pageSize": "20",
        }

        with httpx.Client(http2=True, timeout=15) as client:
            r = client.get(
                f"{API_BASE}/v2/family/enduserapi/getCommonUsedDeviceList",
                headers=self.headers(),
                params=params,
            )
            r.raise_for_status()
            data = r.json()

        if data.get("code") != 200:
            raise OmniBreezeApiError(f"Device list failed: {data}")

        devices: list[OmniBreezeDevice] = []

        for item in (data.get("data") or {}).get("list") or []:
            device_key = item.get("deviceKey")
            product_key = item.get("productKey")

            if not device_key or not product_key:
                continue

            previous_state = {}
            if device_key in self.devices and self.devices[device_key].state:
                previous_state = dict(self.devices[device_key].state or {})

            device = OmniBreezeDevice(
                device_key=device_key,
                name=item.get("deviceName") or device_key,
                product_key=product_key,
                product_name=item.get("productName"),
                online=bool(item.get("onlineStatus")),
                state=previous_state,
            )

            self.devices[device_key] = device
            devices.append(device)

        return devices

    def parse_bool(self, value: Any) -> bool:
        return str(value).strip().lower() in ("true", "1", "yes", "on")

    def parse_int(self, value: Any, default: Any = None) -> Any:
        try:
            return int(value)
        except Exception:
            return default

    def _fetch_business_attributes(
        self, device: OmniBreezeDevice, *, deadline: float | None = None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        params = {
            "dk": device.device_key,
            "pk": device.product_key,
        }

        if deadline is None:
            headers = self.headers()
            timeout = 15
        else:
            headers = self.headers(auth=False)
            headers["authorization"] = self.get_auth_header(remaining_time(deadline))
            headers["cache-control"] = "no-cache"
            timeout = remaining_time(deadline)

        with httpx.Client(http2=True, timeout=timeout) as client:
            r = client.get(
                f"{API_BASE}/v2/binding/enduserapi/getDeviceBusinessAttributes",
                headers=headers,
                params=params,
            )
            r.raise_for_status()
            data = r.json()

        if not isinstance(data, dict) or data.get("code") != 200:
            raise OmniBreezeApiError("Business attributes failed")

        details = data.get("data")
        if not isinstance(details, dict):
            raise OmniBreezeApiError("Invalid business attributes response")
        device_data = details.get("deviceData") or {}
        tsl_items = details.get("customizeTslInfo") or []
        if not isinstance(device_data, dict) or not isinstance(tsl_items, list):
            raise OmniBreezeApiError("Invalid business attributes response")

        attrs = {}
        for item in tsl_items:
            if isinstance(item, dict):
                code = item.get("resourceCode")
                if isinstance(code, str) and code:
                    attrs[code] = item.get("resourceValce")

        return attrs, device_data

    def get_business_attributes(self, device: OmniBreezeDevice) -> dict[str, Any]:
        attrs, device_data = self._fetch_business_attributes(device)

        mode_value = self.parse_int(
            attrs.get("working_mode"),
            (device.state or {}).get("mode", 0),
        )

        state = {
            "online": device.online,
            "product_key": device.product_key,
            "product_name": device.product_name,
            "temperature": self.parse_int(attrs.get("temperature")),
            "power": "on" if self.parse_bool(attrs.get("switch")) else "off",
            "speed": self.parse_int(attrs.get("wind_speed"), 0),
            "oscillation": "on" if self.parse_bool(attrs.get("swing_wind")) else "off",
            "sound": "on" if self.parse_bool(attrs.get("sound")) else "off",
            "light": "on" if self.parse_bool(attrs.get("screen_display")) else "off",
            "countdown": self.parse_int(attrs.get("countdown"), 0),
            "mode": mode_value,
            "battery": device_data.get("battery"),
            "voltage": device_data.get("voltage"),
            "signal_strength": device_data.get("signalStrength"),
            "firmware": device_data.get("version"),
        }

        device.state = state
        return state

    def refresh_all(self) -> dict[str, OmniBreezeDevice]:
        devices = self.get_devices()

        for device in devices:
            try:
                self.get_business_attributes(device)
            except Exception as exc:
                device.state = device.state or {}
                device.state["error"] = str(exc)

        return self.devices.copy()

    def enc_remaining_length(self, length: int) -> bytes:
        out = bytearray()

        while True:
            digit = length % 128
            length //= 128

            if length > 0:
                digit |= 0x80

            out.append(digit)

            if length == 0:
                break

        return bytes(out)

    def utf8_field(self, text: str) -> bytes:
        data = text.encode("utf-8")
        return len(data).to_bytes(2, "big") + data

    def mqtt_connect_packet(self, client_id: str, password: str) -> bytes:
        variable_header = (
            self.utf8_field("MQTT")
            + bytes([0x04])
            + bytes([0x42])
            + (40).to_bytes(2, "big")
        )
        payload = self.utf8_field(client_id) + self.utf8_field(password)
        body = variable_header + payload
        return bytes([0x10]) + self.enc_remaining_length(len(body)) + body

    def mqtt_publish_packet(self, packet_id: int, topic: str, payload: bytes) -> bytes:
        body = self.utf8_field(topic) + packet_id.to_bytes(2, "big") + payload
        return bytes([0x32]) + self.enc_remaining_length(len(body)) + body

    def build_payload(
        self,
        control_id: int,
        value: int | None = None,
        msg_type: int = 0x0013,
    ) -> bytes:
        seq = int(time.time() * 1000) & 0xFFFF
        body_without_checksum = (
            seq.to_bytes(2, "big")
            + msg_type.to_bytes(2, "big")
            + control_id.to_bytes(2, "big")
        )

        if value is not None:
            body_without_checksum += value.to_bytes(2, "big")

        checksum = sum(body_without_checksum) & 0xFF
        body = bytes([checksum]) + body_without_checksum

        return b"\xaa\xaa" + len(body).to_bytes(2, "big") + body

    def _mqtt_packets(self, ws: websocket.WebSocket, deadline: float):
        """Yield MQTT packets, including packets split across WebSocket messages."""
        buffer = bytearray()
        while True:
            ws.settimeout(remaining_time(deadline))
            data = ws.recv()
            if not isinstance(data, bytes) or not data:
                raise OmniBreezeApiError("MQTT connection closed or sent non-binary data")
            buffer.extend(data)

            while len(buffer) >= 2:
                length = 0
                for index, digit in enumerate(buffer[1:5], start=1):
                    length += (digit & 0x7F) << (7 * (index - 1))
                    if digit < 0x80:
                        break
                else:
                    if len(buffer) >= 5:
                        raise OmniBreezeApiError("Invalid MQTT remaining length")
                    break

                end = index + 1 + length
                if end > 65536:
                    raise OmniBreezeApiError("Unexpected MQTT packet size")
                if len(buffer) < end:
                    break
                remaining_time(deadline)
                yield buffer[0], bytes(buffer[index + 1 : end])
                del buffer[:end]

    def _publish_controls(
        self,
        device: OmniBreezeDevice,
        controls: list[tuple[int, int | None]],
        password: str,
        deadline: float,
    ) -> None:
        if not self.uid:
            raise OmniBreezeApiError("Could not autodetect UID")

        prefix = f"qu_{self.uid}_"
        client_id = prefix + secrets.token_hex(8)[:max(8, 23 - len(prefix))]
        topic = f"q/1/d/qd{device.product_key}{device.device_key}/bus"
        ws = websocket.create_connection(
            MQTT_URL,
            subprotocols=["mqtt"],
            origin="https://iot-south.netprisma.us:8443",
            sslopt={"cert_reqs": ssl.CERT_REQUIRED},
            timeout=remaining_time(deadline),
        )

        try:
            ws.settimeout(remaining_time(deadline))
            ws.send_binary(self.mqtt_connect_packet(client_id, password))
            packets = self._mqtt_packets(ws, deadline)
            if next(packets) != (0x20, b"\x00\x00"):
                raise OmniBreezeApiError("MQTT CONNACK rejected")

            packet_id = secrets.randbelow(65535) + 1
            for control_id, value in controls:
                payload = self.build_payload(control_id, value)
                ws.settimeout(remaining_time(deadline))
                ws.send_binary(self.mqtt_publish_packet(packet_id, topic, payload))
                for packet_type, body in packets:
                    if packet_type == 0x40 and body == packet_id.to_bytes(2, "big"):
                        _LOGGER.debug(
                            "MQTT PUBACK matched packet %d for control %#06x on %s",
                            packet_id, control_id, device.name,
                        )
                        break
                    _LOGGER.debug(
                        "Ignoring MQTT packet %#04x while waiting for PUBACK %d on %s",
                        packet_type, packet_id, device.name,
                    )
                packet_id = packet_id % 65535 + 1
        finally:
            ws.shutdown()

    def _reported_controls(self, attrs: dict[str, Any]) -> dict[str, Any]:
        reported = {}
        for key, resource in REPORT_PROPERTIES.items():
            value = attrs.get(resource)
            if key in ("mode", "speed", "countdown"):
                if type(value) in (str, int):
                    parsed = self.parse_int(value)
                    if parsed is not None:
                        reported[key] = parsed
            elif str(value).strip().lower() in ("true", "1", "yes", "on", "false", "0", "no", "off"):
                reported[key] = "on" if self.parse_bool(value) else "off"
        return reported

    def _verify_controls(
        self, device: OmniBreezeDevice, expected: dict[str, Any], deadline: float
    ) -> dict[str, Any]:
        while True:
            attrs, _ = self._fetch_business_attributes(device, deadline=deadline)
            remaining_time(deadline)
            reported = self._reported_controls(attrs)
            actual = {key: reported.get(key) for key in expected}
            _LOGGER.debug(
                "Command state verification for %s expected %s, reported %s",
                device.name, expected, actual,
            )
            if actual == expected:
                return reported
            time.sleep(min(VERIFY_INTERVAL, remaining_time(deadline)))

    def _send_with_retries(
        self, device: OmniBreezeDevice, action: str, deadline: float
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if action.startswith("speed:"):
            # Preserve the speed-before-power order even when the cloud's
            # previous report incorrectly says the fan is already on.
            controls = [(0x001A, int(action.split(":", 1)[1])), ACTIONS["on"]]
        else:
            controls = [ACTIONS[action]]

        expected = {}
        for control_id, value in controls:
            key, fixed_value = CONTROL_PROPERTIES[control_id]
            expected[key] = fixed_value if value is None else value

        start = time.monotonic()
        attempts = 0
        reason = "command deadline reached"
        for attempt in range(1, self.command_attempts + 1):
            if time.monotonic() >= deadline:
                break
            attempts = attempt
            _LOGGER.debug(
                "Command %s on %s attempt %d/%d", action, device.name, attempt, self.command_attempts
            )
            phase = "authentication"
            try:
                password = self.get_auth_header(min(AUTH_TIMEOUT, remaining_time(deadline)))
                phase = "MQTT acknowledgment"
                self._publish_controls(
                    device, controls, password, min(deadline, time.monotonic() + MQTT_TIMEOUT)
                )
                phase = "state verification"
                reported = self._verify_controls(
                    device, expected, min(deadline, time.monotonic() + VERIFY_TIMEOUT)
                )
            except (TimeoutError, websocket.WebSocketTimeoutException, httpx.TimeoutException):
                reason = f"{phase} timed out"
            except (OmniBreezeApiError, OSError, websocket.WebSocketException, httpx.HTTPError, ValueError) as exc:
                # Exception text can contain vendor response bodies or headers.
                reason = f"{phase} failed ({type(exc).__name__})"
            else:
                _LOGGER.debug(
                    "Command %s on %s confirmed on attempt %d in %.2fs",
                    action, device.name, attempt, time.monotonic() - start,
                )
                return expected, reported

            _LOGGER.debug("Command %s on %s attempt %d: %s", action, device.name, attempt, reason)
            if attempt < self.command_attempts and time.monotonic() < deadline:
                time.sleep(max(0, min(0.15 * attempt, MAX_RETRY_DELAY, deadline - time.monotonic())))

        elapsed = time.monotonic() - start
        _LOGGER.debug(
            "Command %s on %s failed after %d attempt(s) in %.2fs: %s",
            action, device.name, attempts, elapsed, reason,
        )
        raise OmniBreezeCommandError(
            f"OmniBreeze could not confirm {action} after {attempts} attempt(s) in {elapsed:.1f}s: {reason}"
        )

    def send_action(
        self, device: OmniBreezeDevice, action: str, deadline: float, mute: bool = False
    ) -> dict[str, Any]:
        """Run a device command in the executor and return reported control values."""
        if mute and (device.state or {}).get("sound") == "on" and (
            action.startswith("speed:") or action.startswith("osc_")
        ):
            self._mute_if_possible(device, deadline)

        verified, reported = self._send_with_retries(device, action, deadline)
        if (
            mute
            and deadline - time.monotonic() > MUTE_TIMEOUT
            and reported.get("sound") == "on"
            and (
                action == "on" or action.startswith("speed:")
                or (action == "off" and (device.state or {}).get("power") == "off")
            )
        ):
            verified.update(self._mute_if_possible(device, deadline))
        return verified

    def _mute_if_possible(self, device: OmniBreezeDevice, deadline: float) -> dict[str, Any]:
        try:
            verified, _ = self._send_with_retries(
                device, "sound_off", min(deadline, time.monotonic() + MUTE_TIMEOUT)
            )
            return verified
        except OmniBreezeCommandError:
            # A convenience mute must not block or fail the requested control.
            return {}

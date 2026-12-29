# Copyright 2024-2026 Ken Sanislo
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Honda Generator BLE API.

Provides BLE communication with Honda generators (EU2200i, EU3200i, EM5000SX, EM6500SX, EU7000is)
for diagnostics and control via Bluetooth Low Energy.

Two architectures are supported:
- Poll: Request-response diagnostic reads (EU2200i, EM5000SX, EM6500SX, EU7000is)
- Push: Continuous CAN data stream (EU3200i)
"""

import asyncio
import logging
import re
import struct
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import IntEnum, StrEnum

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection

# BLE UUIDs - Remote Control Service (066B0001-...)
REMOTE_CONTROL_SERVICE_UUID = "066B0001-5D90-4939-A7BA-7B9222F53E81"
ENGINE_CONTROL_CHAR = "066B0002-5D90-4939-A7BA-7B9222F53E81"
ENGINE_STATUS_CHAR = "066B0003-5D90-4939-A7BA-7B9222F53E81"
CONTROL_SEQUENCE_CONFIG_CHAR = "066B0004-5D90-4939-A7BA-7B9222F53E81"
SERIAL_NUMBER_CHAR = "066B0005-5D90-4939-A7BA-7B9222F53E81"
AUTHENTICATION_CHAR = "066B0006-5D90-4939-A7BA-7B9222F53E81"
CHANGE_PASSWORD_CHAR = "066B0007-5D90-4939-A7BA-7B9222F53E81"

# BLE UUIDs - Diagnostic Control Service (B4EF0001-...)
DIAGNOSTIC_SERVICE_UUID = "B4EF0001-62D2-483C-8293-119E2A99A82B"
DIAGNOSTIC_COMMAND_CHAR = "B4EF0002-62D2-483C-8293-119E2A99A82B"
DIAGNOSTIC_RESPONSE_CHAR = "B4EF0003-62D2-483C-8293-119E2A99A82B"
FIRMWARE_VERSION_CHAR = "B4EF0004-62D2-483C-8293-119E2A99A82B"
UNIT_OPERATION_CHAR = "B4EF0005-62D2-483C-8293-119E2A99A82B"

# BLE UUIDs - Generator Data Service (01B60001-...) - Used by both Poll (ECO mode) and Push
GENERATOR_DATA_SERVICE_UUID = "01B60001-875A-4C56-B8BF-5103CAFAEEC7"
GENERATOR_DATA_REQUEST_CHAR = "01B60002-875A-4C56-B8BF-5103CAFAEEC7"
GENERATOR_DATA_RESPONSE_CHAR = "01B60003-875A-4C56-B8BF-5103CAFAEEC7"
GENERATOR_CAN_DATA_CHAR = "01B60004-875A-4C56-B8BF-5103CAFAEEC7"
GENERATOR_ERROR_WARNING_CHAR = "01B60005-875A-4C56-B8BF-5103CAFAEEC7"

# BLE UUIDs - BT Unit Service (92CD0001-...) - Push architecture auth and serial number
BT_UNIT_SERVICE_UUID = "92CD0001-4F59-4599-A73C-C92C4AC7AADE"
BT_AUTH_CHAR = "92CD0002-4F59-4599-A73C-C92C4AC7AADE"
BT_SERIAL_CHAR = "92CD0007-4F59-4599-A73C-C92C4AC7AADE"  # Serial number characteristic


class Architecture(StrEnum):
    """Generator communication architecture."""

    POLL = "poll"  # Request-response diagnostic reads
    PUSH = "push"  # Continuous CAN data stream


# === Authentication / unlock protocol ===
# The generator unlocks via a fixed 9-byte frame written to the authentication
# (unlock) characteristic: byte 0 is the permission level, bytes 1-8 are the
# password as ASCII, zero-padded to fill the buffer. Changing a password uses the
# same 9-byte layout written to the change-password characteristic, with byte 0
# being a change flag instead of a permission level.
UNLOCK_FRAME_LEN = 9
DEFAULT_PASSWORD = "00000000"
_ALL_ZERO_RE = re.compile(r"^[0]*$")


class Permission(IntEnum):
    """Unlock permission level (byte 0 of the unlock frame)."""

    OWNER = 0x01
    GUEST = 0x02
    RESET = 0x03


class ChangePasswordFlag(IntEnum):
    """Change-password flag (byte 0 of the change-password frame)."""

    OWNER = 0x10  # Change owner password
    GUEST = 0x20  # Change guest password
    GUEST_WITH_VALIDITY = 0x21  # Change guest password and enable guest validity


def normalize_password(pwd: str) -> str:
    """Normalize a password to the form the generator expects.

    An all-zero or empty password is the "unset"/default credential; the generator
    treats it as the 8-character default regardless of how many zeros were entered.
    """
    return DEFAULT_PASSWORD if _ALL_ZERO_RE.fullmatch(pwd or "") else pwd


def _build_password_frame(flag: int, pwd: str) -> bytearray:
    """Build a 9-byte frame: [flag/permission][ASCII password, zero-padded]."""
    frame = bytearray(UNLOCK_FRAME_LEN)
    frame[0] = int(flag)
    encoded = normalize_password(pwd).encode("ascii")[: UNLOCK_FRAME_LEN - 1]
    frame[1 : 1 + len(encoded)] = encoded
    return frame


def build_unlock_frame(permission: Permission, pwd: str) -> bytearray:
    """Build the 9-byte unlock frame: [permission][ASCII password, zero-padded].

    For the legacy default "00000000" this is byte-for-byte identical to the
    historical write ``bytearray([0x01]) + b"00000000"``.
    """
    return _build_password_frame(int(permission), pwd)


def build_change_password_frame(flag: ChangePasswordFlag, new_pwd: str) -> bytearray:
    """Build the 9-byte change-password frame: [flag][ASCII new password, padded]."""
    return _build_password_frame(int(flag), new_pwd)


# Credential formats the generators accept. Poll models use a 4-digit numeric PIN;
# the Push EU3200i uses an up-to-8 alphanumeric factory password. We enforce these
# so a user cannot configure a value the generator would reject, which could
# otherwise risk setting an unrecoverable credential on the device.
PIN_PATTERN = re.compile(r"^[0-9]{4}$")
PASSWORD_PATTERN = re.compile(r"^[A-Za-z0-9]{1,8}$")


def is_valid_credential(architecture: Architecture, value: str) -> bool:
    """Return True if the credential is valid for the given architecture."""
    pattern = PASSWORD_PATTERN if architecture == Architecture.PUSH else PIN_PATTERN
    return bool(pattern.fullmatch(value or ""))


# GATT error phrases that indicate the read was rejected because the unlock did
# not succeed (wrong password), rather than a transient connection problem.
_AUTH_ERROR_PHRASES = ("not permitted", "authoriz", "authentication", "insufficient")


def _is_permission_error(exc: BaseException) -> bool:
    """Return True if a BLE error indicates the unlock/password was rejected."""
    message = str(exc).lower()
    return any(phrase in message for phrase in _AUTH_ERROR_PHRASES)


# Serial number prefix to model name mapping
SERIAL_PREFIX_TO_MODEL: dict[str, str] = {
    "EAMT": "EU2200i",
    "EBKJ": "EU3200i",
    "EBMC": "EM5000SX",
    "EBJC": "EM6500SX",
    "EEJD": "EU7000is",
}

# Device name prefix to architecture mapping (BLE advertised name is the serial prefix)
DEVICE_NAME_TO_ARCHITECTURE: dict[str, Architecture] = {
    "EAMT": Architecture.POLL,  # EU2200i
    "EBKJ": Architecture.PUSH,  # EU3200i
    "EBMC": Architecture.POLL,  # EM5000SX
    "EBJC": Architecture.POLL,  # EM6500SX
    "EEJD": Architecture.POLL,  # EU7000is
}


@dataclass(frozen=True)
class ModelSpec:
    """Specifications for a generator model."""

    name: str
    max_power_watts: int
    fuel_tank_liters: float
    remote_start: bool
    fuel_sensor: bool
    eco_control: bool
    guest_mode: bool
    control_sequence: bytes | None
    architecture: Architecture = Architecture.POLL
    # Identifier that selects this model's diagnostic register map (see
    # ENGINE_PROFILES). Different models with the same controller share a map;
    # a wrong map reads inert registers (all-zero) or the wrong quantity.
    engine_unit: str = "Z44A"
    can_set_password: bool = False
    # Whether the user must supply a credential. The EU2200i has no settable PIN
    # and no factory Bluetooth code, so it always uses the default - we can skip
    # prompting for it. The EU3200i, despite not having a settable PIN, ships with
    # a factory Bluetooth code (printed in the manual), so it still needs one.
    requires_password: bool = True
    # Whether to expose the Output Voltage sensor (byte 3 of the engine drive
    # status frame). That byte is not a confirmed voltage reading on every
    # model: on the EU7000is it reads ~145 V against ~123 V measured at the
    # outlet, and the EM5000SX/EM6500SX controllers have no voltage reading,
    # so the sensor is hidden on those models.
    output_voltage_sensor: bool = True


MODEL_SPECS: dict[str, ModelSpec] = {
    "EU2200i": ModelSpec(
        "EU2200i",
        2200,
        3.6,
        False,
        False,
        False,
        False,
        bytes([0x01, 0x50, 0x3C, 0x00, 0x00]),
        Architecture.POLL,
        engine_unit="Z44A",
        requires_password=False,
    ),
    "EU3200i": ModelSpec(
        "EU3200i",
        3200,
        4.7,
        False,
        True,
        False,
        False,
        None,
        Architecture.PUSH,
        engine_unit="Z45A",
    ),
    "EM5000SX": ModelSpec(
        "EM5000SX",
        5000,
        23.47,
        True,
        False,
        True,
        True,
        bytes([0x03, 0x3C, 0x28, 0x3C, 0x28]),
        Architecture.POLL,
        engine_unit="Z23W",
        can_set_password=True,
        output_voltage_sensor=False,
    ),
    "EM6500SX": ModelSpec(
        "EM6500SX",
        6500,
        23.47,
        True,
        False,
        True,
        True,
        bytes([0x03, 0x3C, 0x28, 0x3C, 0x28]),
        Architecture.POLL,
        engine_unit="Z23W",
        can_set_password=True,
        output_voltage_sensor=False,
    ),
    "EU7000is": ModelSpec(
        "EU7000is",
        7000,
        19.31,
        True,
        True,
        False,
        True,
        bytes([0x02, 0x3C, 0x28, 0x28, 0x3C]),
        Architecture.POLL,
        engine_unit="Z37A",
        can_set_password=True,
        output_voltage_sensor=False,
    ),
}


def get_model_spec(model: str) -> ModelSpec | None:
    """Get the specification for a model."""
    return MODEL_SPECS.get(model)


# Engine event code to translation key mapping
ENGINE_EVENT_KEYS: dict[int, str] = {
    0: "no_event",
    1: "engine_start",
    2: "engine_stop",
    3: "error",
    4: "voltage_drop",
}

# Engine error code to translation key mapping
ENGINE_ERROR_KEYS: dict[int, str] = {
    0: "no_error",
    1: "co_detected",
    2: "stop_failure",
    3: "continuous_restarting",
    5: "starting_circuit_fault",
}

# All possible engine event/error options for enum sensors
ENGINE_EVENT_OPTIONS: list[str] = list(ENGINE_EVENT_KEYS.values())
ENGINE_ERROR_OPTIONS: list[str] = list(ENGINE_ERROR_KEYS.values())

_LOGGER = logging.getLogger(__name__)

# Sanity bounds for sensor values (to catch corrupted BLE data)
BOUNDS_RUNTIME_HOURS = (0, 100000)  # 0 to 100k hours
BOUNDS_CURRENT = (0.0, 50.0)  # 0 to 50 amps
BOUNDS_POWER = (0, 10000)  # 0 to 10000 VA
BOUNDS_FUEL_LEVEL = (0, 100)  # 0 to 100 percent
BOUNDS_FUEL_REMAINING = (0, 1440)  # 0 to 24 hours in minutes

# ECO mode function command codes (for Generator Data Service)
FUNC_START_ECO = 0x1027
FUNC_STOP_ECO = 0x1028


class DeviceType(StrEnum):
    """Honda generator device types."""

    RUNTIME_HOURS = "runtime_hours"
    CURRENT = "current"
    POWER = "power"
    ECO_MODE = "eco_mode"
    ENGINE_EVENT = "engine_event"
    ENGINE_RUNNING = "engine_running"
    ENGINE_ERROR = "engine_error"
    OUTPUT_VOLTAGE = "output_voltage"
    FUEL_LEVEL = "fuel_level"
    FUEL_REMAINING_TIME = "fuel_remaining_time"
    # EU3200i-specific types (Push architecture)
    FUEL_VOLUME_ML = "fuel_volume_ml"  # Fuel volume in milliliters
    FUEL_REMAINS_LEVEL = "fuel_remains_level"  # Discrete fuel level (0-17)
    OUTPUT_VOLTAGE_SETTING = "output_voltage_setting"  # Configured output voltage


class DiagnosticCategory(StrEnum):
    """Categories of diagnostic reads that can be independently skipped.

    Registers vary per ECU; see ENGINE_PROFILES for the actual addresses. The
    examples below are the EU2200i (Z44A) registers for reference only.
    """

    WARNINGS_FAULTS = "warnings_faults"  # e.g. C'10, D'10, D'11
    RUNTIME_HOURS = "runtime_hours"  # e.g. B'00, B'01
    CURRENT = "current"  # e.g. B'13, B'14
    POWER = "power"  # e.g. B'17, B'18
    ECO_MODE = "eco_mode"  # e.g. B'19
    FUEL = "fuel"  # EU7000is only (Z37A: B'40, B'41, B'42)


# Map DeviceType to DiagnosticCategory (only for types that require reads)
DEVICE_TYPE_TO_DIAGNOSTIC: dict[DeviceType, DiagnosticCategory] = {
    DeviceType.RUNTIME_HOURS: DiagnosticCategory.RUNTIME_HOURS,
    DeviceType.CURRENT: DiagnosticCategory.CURRENT,
    DeviceType.POWER: DiagnosticCategory.POWER,
    DeviceType.ECO_MODE: DiagnosticCategory.ECO_MODE,
    DeviceType.FUEL_LEVEL: DiagnosticCategory.FUEL,
    DeviceType.FUEL_REMAINING_TIME: DiagnosticCategory.FUEL,
}


# Device metadata: maps DeviceType to display name
DEVICE_NAMES: dict[DeviceType, str] = {
    DeviceType.RUNTIME_HOURS: "Runtime Hours",
    DeviceType.CURRENT: "Output Current",
    DeviceType.POWER: "Output Power",
    DeviceType.ECO_MODE: "ECO Mode",
    DeviceType.ENGINE_EVENT: "Engine Event",
    DeviceType.ENGINE_RUNNING: "Engine Status",
    DeviceType.ENGINE_ERROR: "Engine Error",
    DeviceType.OUTPUT_VOLTAGE: "Output Voltage",
    DeviceType.FUEL_LEVEL: "Fuel Level",
    DeviceType.FUEL_REMAINING_TIME: "Fuel Remaining Time",
    # EU3200i-specific names
    DeviceType.FUEL_VOLUME_ML: "Fuel Volume",
    DeviceType.FUEL_REMAINS_LEVEL: "Fuel Gauge Level",
    DeviceType.OUTPUT_VOLTAGE_SETTING: "Output Voltage Setting",
}


# Device types for Poll architecture models
DEVICE_TYPES_POLL: list[DeviceType] = [
    DeviceType.RUNTIME_HOURS,
    DeviceType.CURRENT,
    DeviceType.POWER,
    DeviceType.ECO_MODE,
    DeviceType.ENGINE_EVENT,
    DeviceType.ENGINE_RUNNING,
    DeviceType.ENGINE_ERROR,
    DeviceType.OUTPUT_VOLTAGE,
    DeviceType.FUEL_LEVEL,
    DeviceType.FUEL_REMAINING_TIME,
]

# Device types for Push architecture models (EU3200i)
DEVICE_TYPES_PUSH: list[DeviceType] = [
    DeviceType.RUNTIME_HOURS,
    DeviceType.CURRENT,
    DeviceType.POWER,
    DeviceType.ECO_MODE,
    DeviceType.ENGINE_RUNNING,
    DeviceType.OUTPUT_VOLTAGE,
    DeviceType.FUEL_LEVEL,
    DeviceType.FUEL_VOLUME_ML,
    DeviceType.FUEL_REMAINS_LEVEL,
    DeviceType.FUEL_REMAINING_TIME,
    DeviceType.OUTPUT_VOLTAGE_SETTING,
]

# All device types (for backwards compatibility)
DEVICE_TYPES: list[DeviceType] = DEVICE_TYPES_POLL


# ---------------------------------------------------------------------------
# Per-controller diagnostic register maps ("engine profiles")
#
# Each poll model's diagnostics live at model-specific (group, register)
# addresses with model-specific decoders. Earlier revisions applied a single
# map to every poll model, which is why the EU7000is reported 0 A / 0 VA (it
# read registers that are inert on its controller) and mis-scaled fuel. These
# profiles give each controller its own correct map.
#
# Profiles in use: Z44A (EU2200i), Z37A (EU7000is), Z23W (EM5000SX /
# EM6500SX). The EU3200i is CAN/push and handled by PushAPI, not here.
# ---------------------------------------------------------------------------

# EU7000is fuel tank capacity (liters); fuel level register is liters * 10.
Z37A_FUEL_TANK_LITERS = 19.31


def _u16(data: bytes, offset: int = 0) -> int:
    """Unsigned big-endian 16-bit value from data[offset:offset + 2]."""
    return int.from_bytes(data[offset : offset + 2], "big")


def _s16(data: bytes, offset: int = 0) -> int:
    """Signed big-endian 16-bit value from data[offset:offset + 2]."""
    return int.from_bytes(data[offset : offset + 2], "big", signed=True)


def _decode_z37a_current(data: bytes) -> float:
    """EU7000is output current: sum of the two 120 V legs, in amps.

    Registers B10/B11 and B20/B21 are two big-endian legs; they are summed
    and scaled by 0.1, then readings below 0.6 A are floored to 0.
    """
    amps = (_u16(data, 0) + _u16(data, 2)) * 0.1
    return 0.0 if amps < 0.6 else round(amps, 1)


def _decode_z37a_power(data: bytes) -> int:
    """EU7000is output power (B36/B37): big-endian watts, floored below 300 W."""
    watts = _u16(data)
    return 0 if watts < 300 else watts


def _decode_z37a_fuel_level(data: bytes) -> int | None:
    """EU7000is fuel level (B40): raw byte * 0.1 = liters, reported as percent.

    0xFF is the "no data" sentinel (not full) and maps to unknown.
    """
    if data[0] == 0xFF:
        return None
    liters = data[0] * 0.1
    return round(liters / Z37A_FUEL_TANK_LITERS * 100)


def _decode_z37a_fuel_remaining(data: bytes) -> int | None:
    """EU7000is fuel remaining (B41/B42): big-endian tenths-of-hours -> minutes.

    0xFFFF is the "unavailable" sentinel and maps to unknown.
    """
    raw = _u16(data)
    if raw == 0xFFFF:
        return None
    return round(raw * 0.1 * 60)


def _decode_z23w_hours(data: bytes) -> int:
    """EM5000SX/EM6500SX engine hours (0/50..0/53): BE32 * 0.256 / 3600 hours."""
    return round(int.from_bytes(data[:4], "big") * 0.256 / 3600)


def _z23w_amps(current_raw: int) -> float:
    """Convert a Z23W raw current reading to amps."""
    return current_raw * 5 * 49.915 / 1024


def _decode_z23w_current(data: bytes) -> float:
    """EM output current (0/D2, 0/D3): derived from the raw current word."""
    return round(_z23w_amps(_u16(data)), 1)


def _decode_z23w_power(data: bytes) -> int:
    """EM output power: computed V x I from two voltage legs and a current word.

    Registers 0/00..0/03 are two voltage legs (raw * 5 / 64 volts); 0/D2, 0/D3
    are the raw current word. Power = mean(leg voltages) * amps, floored at 50 W.
    """
    v1 = _u16(data, 0) * 5 / 64
    v2 = _u16(data, 2) * 5 / 64
    amps = _z23w_amps(_u16(data, 4))
    watts = (v1 + v2) / 2 * amps
    return 0 if watts < 50 else round(watts)


@dataclass(frozen=True)
class DiagnosticRead:
    """How to read and decode one diagnostic quantity on one engine unit."""

    registers: tuple[tuple[str, str], ...]
    decode: Callable[[bytes], int | float | bool | None]
    bounds: tuple[float, float] | None = None


@dataclass(frozen=True)
class EngineProfile:
    """Diagnostic register map for one ECU (engine unit).

    ``warning_registers`` / ``fault_registers`` are read big-endian in the
    order listed and packed into the raw bitfield (this reproduces the legacy
    Z44A ``>H`` faults / single-byte warnings read exactly). Multi-byte bit
    order for the wider Z37A tables follows the same convention; if a real
    fault report ever shows mislabeled codes, the byte order here is the first
    thing to revisit.
    """

    diagnostics: dict[DeviceType, DiagnosticRead]
    warning_registers: tuple[tuple[str, str], ...] = ()
    fault_registers: tuple[tuple[str, str], ...] = ()


ENGINE_PROFILES: dict[str, EngineProfile] = {
    # EU2200i — the original/legacy map. Preserved exactly (big-endian over
    # ascending registers == the previous struct(">h")/[0] reads).
    "Z44A": EngineProfile(
        diagnostics={
            DeviceType.RUNTIME_HOURS: DiagnosticRead(
                (("B", "00"), ("B", "01")), _s16, BOUNDS_RUNTIME_HOURS
            ),
            DeviceType.CURRENT: DiagnosticRead(
                (("B", "13"), ("B", "14")),
                lambda d: _s16(d) / 10,
                BOUNDS_CURRENT,
            ),
            DeviceType.POWER: DiagnosticRead(
                (("B", "17"), ("B", "18")),
                lambda d: _s16(d) * 10,
                BOUNDS_POWER,
            ),
            DeviceType.ECO_MODE: DiagnosticRead(
                (("B", "19"),), lambda d: not bool(d[0] & 1)
            ),
        },
        warning_registers=(("C", "10"),),
        fault_registers=(("D", "10"), ("D", "11")),
    ),
    # EU7000is
    "Z37A": EngineProfile(
        diagnostics={
            DeviceType.RUNTIME_HOURS: DiagnosticRead(
                (("B", "00"), ("B", "01")), _u16, BOUNDS_RUNTIME_HOURS
            ),
            DeviceType.CURRENT: DiagnosticRead(
                (("B", "10"), ("B", "11"), ("B", "20"), ("B", "21")),
                _decode_z37a_current,
                BOUNDS_CURRENT,
            ),
            DeviceType.POWER: DiagnosticRead(
                (("B", "36"), ("B", "37")), _decode_z37a_power, BOUNDS_POWER
            ),
            DeviceType.ECO_MODE: DiagnosticRead(
                (("B", "16"),), lambda d: d[0] in (0, 2)
            ),
            DeviceType.FUEL_LEVEL: DiagnosticRead(
                (("B", "40"),), _decode_z37a_fuel_level, BOUNDS_FUEL_LEVEL
            ),
            DeviceType.FUEL_REMAINING_TIME: DiagnosticRead(
                (("B", "41"), ("B", "42")),
                _decode_z37a_fuel_remaining,
                BOUNDS_FUEL_REMAINING,
            ),
        },
        warning_registers=(("C", "10"), ("C", "11")),
        fault_registers=(
            ("D", "10"),
            ("D", "11"),
            ("D", "12"),
            ("D", "13"),
            ("D", "14"),
            ("D", "15"),
            ("D", "16"),
        ),
    ),
    # EM5000SX / EM6500SX — group 0, computed power, no fuel or alert tables.
    "Z23W": EngineProfile(
        diagnostics={
            DeviceType.RUNTIME_HOURS: DiagnosticRead(
                (("0", "50"), ("0", "51"), ("0", "52"), ("0", "53")),
                _decode_z23w_hours,
                BOUNDS_RUNTIME_HOURS,
            ),
            DeviceType.POWER: DiagnosticRead(
                (
                    ("0", "00"),
                    ("0", "01"),
                    ("0", "02"),
                    ("0", "03"),
                    ("0", "D2"),
                    ("0", "D3"),
                ),
                _decode_z23w_power,
                BOUNDS_POWER,
            ),
            DeviceType.CURRENT: DiagnosticRead(
                (("0", "D2"), ("0", "D3")), _decode_z23w_current, BOUNDS_CURRENT
            ),
            DeviceType.ECO_MODE: DiagnosticRead((("0", "E6"),), lambda d: d[0] == 1),
        },
    ),
}


@dataclass
class Device:
    """API device."""

    device_id: int
    device_unique_id: str
    device_type: DeviceType
    name: str
    state: int | float | bool | str | None


class GeneratorAPIProtocol(ABC):
    """Abstract base class for generator API implementations.

    Defines the common interface for both Poll and Push architecture APIs.
    """

    @property
    @abstractmethod
    def connected(self) -> bool:
        """Return whether the API is connected."""

    @property
    @abstractmethod
    def controller_name(self) -> str:
        """Return the controller address."""

    @property
    @abstractmethod
    def serial(self) -> str | None:
        """Return the generator serial number."""

    @property
    @abstractmethod
    def model(self) -> str | None:
        """Return the generator model name."""

    @property
    @abstractmethod
    def firmware_version(self) -> str | None:
        """Return the generator firmware version."""

    @abstractmethod
    async def connect(self) -> bool:
        """Connect to the generator."""

    @abstractmethod
    async def disconnect(self) -> bool:
        """Disconnect from the generator."""

    @abstractmethod
    async def get_devices(
        self, enabled_categories: set[DiagnosticCategory] | None = None
    ) -> list[Device]:
        """Get all device states."""

    @abstractmethod
    async def engine_stop(self, max_attempts: int = 3) -> bool:
        """Stop the generator engine."""

    async def engine_start(self) -> bool:
        """Start the generator engine (optional, only for models with remote start)."""
        return False

    def stop_diagnostics(self) -> None:
        """Suppress diagnostic reads (e.g., during engine shutdown sequence).

        Sets the shutdown flag so in-flight polling yields to BLE notifications.
        No-op by default; overridden where applicable.
        """

    async def set_eco_mode(self, enabled: bool) -> bool:
        """Set the ECO mode state (optional, only for models with ECO control)."""
        return False

    async def change_password(
        self,
        new_password: str,
        permission: Permission = Permission.OWNER,
        enable_guest: bool = False,
    ) -> bool:
        """Change the owner or guest password (optional, capable models only)."""
        return False

    @staticmethod
    def get_model_from_serial(serial: str) -> str:
        """Get the generator model name from serial number prefix."""
        prefix = serial.split("-")[0] if "-" in serial else serial[:4]
        return SERIAL_PREFIX_TO_MODEL.get(prefix, "Unknown")


class PollAPI(GeneratorAPIProtocol):
    """Honda Generator BLE API for Poll architecture.

    Uses request-response diagnostic reads for EU2200i, EM5000SX, EM6500SX, EU7000is.
    """

    def __init__(
        self,
        ble_device,
        pwd: str,
        on_engine_status_update: "Callable[[int, bool, int, int], None] | None" = None,
    ) -> None:
        """Initialize the API."""
        self._ble_device = ble_device
        self._client: BleakClient | None = None
        self._lock = asyncio.Lock()
        self._queue: asyncio.Queue = asyncio.Queue()
        self.pwd = pwd
        self._connected: bool = False
        self._shutting_down: bool = False
        self._warnings_raw: int = 0
        self._faults_raw: int = 0
        # Engine control notification values
        self._engine_event: int = 0
        self._engine_running: bool = False
        self._engine_error: int = 0
        self._output_voltage: int = 0
        self._on_engine_status_update = on_engine_status_update
        # Device identification (populated during connect)
        self._serial: str | None = None
        self._model: str | None = None
        self._guest_validity: bool = False
        self._firmware_version: str | None = None

    @property
    def connected(self) -> bool:
        """Return whether the API is connected."""
        return self._connected

    @connected.setter
    def connected(self, value: bool) -> None:
        """Set the connected state."""
        self._connected = value

    @property
    def controller_name(self) -> str:
        """Return the controller address."""
        return self._ble_device.address

    @property
    def serial(self) -> str | None:
        """Return the generator serial number (populated during connect)."""
        return self._serial

    @property
    def model(self) -> str | None:
        """Return the generator model name (populated during connect)."""
        return self._model

    @property
    def guest_validity(self) -> bool:
        """Return whether guest mode is enabled on the generator."""
        return self._guest_validity

    @property
    def firmware_version(self) -> str | None:
        """Return the generator firmware version (populated during connect)."""
        return self._firmware_version

    def _on_disconnect(self, _client: BleakClient) -> None:
        """Handle BLE disconnection callback from bleak."""
        if self._shutting_down:
            _LOGGER.debug("BLE device disconnected (expected - shutting down)")
        else:
            _LOGGER.debug(
                "BLE device disconnected unexpectedly from %s",
                self._ble_device.address,
            )
        self.connected = False
        # Don't set _client to None here - let disconnect() handle cleanup
        # Setting it to None here can cause issues if disconnect() is still running

    def _notification_handler(
        self, _sender: BleakGATTCharacteristic, data: bytearray
    ) -> None:
        """Handle BLE notification."""
        self._queue.put_nowait(data)

    def _engine_drive_status_notification_handler(
        self, _sender: BleakGATTCharacteristic, data: bytearray
    ) -> None:
        """Handle ENGINE_DRIVE_STATUS characteristic notification."""
        if len(data) >= 4:
            self._engine_event = data[0]
            self._engine_running = bool(data[1])
            self._engine_error = data[2]
            self._output_voltage = data[3]
            _LOGGER.debug(
                "Engine drive status notification: event=%d, running=%s, error=%d, voltage=%d",
                self._engine_event,
                self._engine_running,
                self._engine_error,
                self._output_voltage,
            )
            if self._on_engine_status_update:
                self._on_engine_status_update(
                    self._engine_event,
                    self._engine_running,
                    self._engine_error,
                    self._output_voltage,
                )

    def _create_command(self, register: str, position: str) -> bytearray:
        """Create diagnostic command with checksum."""
        data = bytearray(
            [
                0x01,
                0x42,
                ord(register[0]),
                ord(position[0]),
                ord(position[1]),
                0x30,
                0x30,
                0x00,
                0x00,  # Checksum placeholder
                0x04,
            ]
        )
        # Calculate XOR checksum of bytes 1-6
        cksum = 0
        for i in range(1, 7):
            cksum ^= data[i]
        data[7] = ord(format(cksum >> 4, "X"))  # High nibble
        data[8] = ord(format(cksum & 0xF, "X"))  # Low nibble
        return data

    def _verify_checksum(self, data: bytearray) -> bool:
        """Verify response checksum."""
        cksum = 0
        for i in range(1, 7):
            cksum ^= data[i]
        expected_high = ord(format(cksum >> 4, "X"))
        expected_low = ord(format(cksum & 0xF, "X"))
        return data[7] == expected_high and data[8] == expected_low

    async def _read_diagnostic(self, register: str, position: str) -> bytes:
        """Read a diagnostic byte from the generator.

        Handles write failures gracefully: even if a write appears to fail at
        the BLE level, the generator may have received it and queued a response.
        Rather than immediately retrying the write (which creates duplicate
        requests and stale responses that desync subsequent reads), we still
        check for a response after a write failure.
        """
        if self._shutting_down:
            _LOGGER.debug(
                "Skipping diagnostic read %s%s: shutting down", register, position
            )
            return b"\x00"

        if not self._client or not self._client.is_connected:
            raise BleakError("Not connected")

        for attempt in range(3):
            if self._shutting_down:
                _LOGGER.debug("Aborting diagnostic read: shutting down")
                return b"\x00"

            # Check if connection was lost (e.g., after engine_stop)
            if not self.connected or not self._client or not self._client.is_connected:
                _LOGGER.debug("Aborting diagnostic read: connection lost")
                raise BleakError("Connection lost")

            # Drain any stale responses sitting in the queue from previous
            # failed attempts or update cycles
            drained = 0
            while not self._queue.empty():
                try:
                    self._queue.get_nowait()
                    drained += 1
                except asyncio.QueueEmpty:
                    break
            if drained:
                _LOGGER.debug(
                    "Drained %d stale response(s) before %s%s attempt %d",
                    drained,
                    register,
                    position,
                    attempt + 1,
                )

            write_succeeded = True
            try:
                await asyncio.wait_for(
                    self._client.write_gatt_char(
                        DIAGNOSTIC_COMMAND_CHAR,
                        self._create_command(register, position),
                    ),
                    timeout=1.0,
                )
            except Exception as exc:
                _LOGGER.debug("Write failed (attempt %d): %s", attempt + 1, exc)
                write_succeeded = False
                if self._shutting_down:
                    return b"\x00"

            await asyncio.sleep(0.1)

            # Try to get the correct response, discarding stale/mismatched
            # responses from previous failed writes or update cycles.
            # Even if the write "failed" at the BLE level, the generator may
            # have received it, so we still check for a response.
            for response_attempt in range(5):
                try:
                    # First read after successful write: generous timeout
                    # First read after failed write: moderate timeout
                    # Subsequent reads: short timeout (draining stale responses)
                    if response_attempt == 0:
                        timeout = 2.0 if write_succeeded else 1.0
                    else:
                        timeout = 0.5
                    raw = await asyncio.wait_for(self._queue.get(), timeout=timeout)
                    data = bytearray(raw[1:])  # Skip first byte
                    if self._verify_checksum(data):
                        # Verify response matches request
                        resp_register = chr(data[2])
                        resp_position = data[3:5].decode()
                        if resp_register != register or resp_position != position:
                            _LOGGER.debug(
                                "Response mismatch (attempt %d.%d): requested %s%s, got %s%s, discarding stale response",
                                attempt + 1,
                                response_attempt + 1,
                                register,
                                position,
                                resp_register,
                                resp_position,
                            )
                            continue
                        result = bytes.fromhex(data[5:7].decode())
                        _LOGGER.debug(
                            "Diagnostic read %s%s: 0x%s%s",
                            register,
                            position,
                            result.hex().upper(),
                            " (recovered after write failure)"
                            if not write_succeeded
                            else "",
                        )
                        return result
                    _LOGGER.debug(
                        "Checksum mismatch (attempt %d.%d)",
                        attempt + 1,
                        response_attempt + 1,
                    )
                except TimeoutError:
                    if response_attempt == 0:
                        _LOGGER.debug(
                            "Response timeout (attempt %d%s)",
                            attempt + 1,
                            ", write had failed" if not write_succeeded else "",
                        )
                    break  # No more responses coming, retry with new write

            await asyncio.sleep(0.2)

        raise APIReadError(
            f"Diagnostic read {register}{position} failed after 3 attempts"
        )

    async def connect(self) -> bool:
        """Connect to the generator following the protocol initialization sequence."""
        if self._shutting_down:
            _LOGGER.debug("Connect aborted: API is shutting down")
            return False

        async with self._lock:
            if self._shutting_down:
                _LOGGER.debug("Connect aborted (in lock): API is shutting down")
                return False

            # === BLE Connection ===
            if self._client is None or not self._client.is_connected:
                _LOGGER.debug(
                    "Initiating BLE connection to %s (name: %s)",
                    self._ble_device.address,
                    getattr(self._ble_device, "name", "unknown"),
                )
                try:
                    self._client = await establish_connection(
                        BleakClient,
                        self._ble_device,
                        self._ble_device.address,
                        disconnected_callback=self._on_disconnect,
                        max_attempts=3,
                    )
                    _LOGGER.debug(
                        "BLE connection established to %s (MTU: %s)",
                        self._ble_device.address,
                        getattr(self._client, "mtu_size", "unknown"),
                    )
                    if self._shutting_down:
                        _LOGGER.debug(
                            "Shutdown requested after connection established, aborting setup"
                        )
                        return False
                except TimeoutError as exc:
                    _LOGGER.debug(
                        "Connection timeout to %s: %s", self._ble_device.address, exc
                    )
                    self._client = None
                    raise APIConnectionError("Connection timeout") from exc
                except BleakError as exc:
                    _LOGGER.debug(
                        "Connection failed to %s: %s", self._ble_device.address, exc
                    )
                    self._client = None
                    raise APIConnectionError(f"Connection failed: {exc}") from exc
            else:
                _LOGGER.debug(
                    "Reusing existing connection to %s", self._ble_device.address
                )

            # Pair
            _LOGGER.debug("Attempting BLE pairing with %s", self._ble_device.address)
            try:
                await self._client.pair()
                _LOGGER.debug("Pairing completed with %s", self._ble_device.address)
            except Exception as exc:
                _LOGGER.debug("Pairing skipped (may already be paired): %s", exc)

            if self._shutting_down:
                _LOGGER.debug("Shutdown requested after pairing, aborting setup")
                return False

            # Subscribe to notifications
            _LOGGER.debug(
                "Subscribing to diagnostic response notifications on %s",
                self._ble_device.address,
            )
            await self._client.start_notify(
                DIAGNOSTIC_RESPONSE_CHAR, self._notification_handler
            )

            _LOGGER.debug(
                "Subscribing to engine status notifications on %s",
                self._ble_device.address,
            )
            await self._client.start_notify(
                ENGINE_STATUS_CHAR, self._engine_drive_status_notification_handler
            )

            if self._shutting_down:
                _LOGGER.debug("Shutdown requested after subscriptions, aborting setup")
                return False

            # === Initialization Sequence (per protocol) ===

            # Step 1: Read guest validity status
            _LOGGER.debug("Reading guest validity status")
            try:
                guest_data = await asyncio.wait_for(
                    self._client.read_gatt_char(CHANGE_PASSWORD_CHAR),
                    timeout=5.0,
                )
                self._guest_validity = bool(guest_data[0]) if guest_data else False
                _LOGGER.debug("Guest validity: %s", self._guest_validity)
            except (TimeoutError, BleakError) as exc:
                _LOGGER.debug("Failed to read guest validity: %s", exc)
                self._guest_validity = False

            if self._shutting_down:
                return False

            # Step 2: Authenticate. Two-step: an all-zero priming frame followed by
            # the owner unlock frame, both written to the same characteristic.
            # Authenticate exactly once - the generator disables commanding after
            # ~10 wrong password attempts, so we must never retry.
            _LOGGER.debug("Sending authentication to %s", self._ble_device.address)
            try:
                await asyncio.wait_for(
                    self._client.write_gatt_char(
                        AUTHENTICATION_CHAR, bytearray(UNLOCK_FRAME_LEN)
                    ),
                    timeout=5.0,
                )
                await asyncio.wait_for(
                    self._client.write_gatt_char(
                        AUTHENTICATION_CHAR,
                        build_unlock_frame(Permission.OWNER, self.pwd),
                    ),
                    timeout=5.0,
                )
            except TimeoutError as exc:
                _LOGGER.debug("Authentication write timed out: %s", exc)
                raise APIConnectionError("Authentication timed out") from exc
            _LOGGER.debug("Authentication sent to %s", self._ble_device.address)

            if self._shutting_down:
                return False

            # Step 3: Read serial number and determine model. The serial
            # characteristic only becomes readable after a successful unlock, so a
            # permission error here means the password was rejected.
            _LOGGER.debug("Reading serial number")
            try:
                serial_data = await asyncio.wait_for(
                    self._client.read_gatt_char(SERIAL_NUMBER_CHAR),
                    timeout=5.0,
                )
                # Serial is ASCII string, strip null padding
                self._serial = serial_data.decode().rstrip("\x00").split(" ")[0]
                self._model = self.get_model_from_serial(self._serial)
                _LOGGER.debug("Serial: %s, Model: %s", self._serial, self._model)
            except (TimeoutError, BleakError) as exc:
                if _is_permission_error(exc):
                    _LOGGER.debug("Serial read rejected (unlock failed): %s", exc)
                    raise APIAuthError("Incorrect password") from exc
                _LOGGER.debug("Failed to read serial number: %s", exc)
                raise APIConnectionError("Failed to read serial number") from exc

            if self._shutting_down:
                return False

            # Step 4: Read and verify control sequence config (check Profile ID only)
            model_spec = get_model_spec(self._model) if self._model else None
            if model_spec and model_spec.control_sequence:
                _LOGGER.debug("Reading control sequence config")
                try:
                    config_data = await asyncio.wait_for(
                        self._client.read_gatt_char(CONTROL_SEQUENCE_CONFIG_CHAR),
                        timeout=5.0,
                    )
                    expected = model_spec.control_sequence
                    expected_profile_id = expected[0]
                    actual_profile_id = config_data[0] if config_data else None

                    if actual_profile_id != expected_profile_id:
                        # A mismatch means the unit is fresh, configured for a
                        # different model, or misidentified. We deliberately do NOT
                        # write the control sequence: it is unknown whether this
                        # characteristic is write-once or has side effects when
                        # rewritten on an already-programmed unit. Writing the wrong
                        # sequence to a misidentified unit could be unrecoverable, so
                        # we log and leave the unit untouched. Safe auto-correction
                        # (gated on first verifying the unit's identity) is deferred
                        # to a future first-time-setup flow.
                        _LOGGER.warning(
                            "Control sequence profile ID mismatch: got 0x%02X, "
                            "expected 0x%02X. Not writing; the generator may need "
                            "initial setup.",
                            actual_profile_id,
                            expected_profile_id,
                        )
                    else:
                        _LOGGER.debug(
                            "Control sequence verified: profile ID 0x%02X, data %s",
                            actual_profile_id,
                            config_data.hex(),
                        )
                except (TimeoutError, BleakError) as exc:
                    _LOGGER.debug("Failed to read control sequence: %s", exc)

            if self._shutting_down:
                return False

            # Step 5: (Disabled) Register serial number.
            # We previously rewrote the serial back to the device on every connect.
            # That is unnecessary for an already-registered unit (we just read the
            # value) and carries the same risk as the control sequence: it is
            # unknown whether this characteristic is write-once or has side effects
            # when rewritten. Registering a user-confirmed serial belongs in a
            # future first-time-setup flow, written once, not on every connect, so
            # we no longer write here.

            if self._shutting_down:
                return False

            # Step 6: Read firmware version
            _LOGGER.debug("Reading firmware version")
            try:
                fw_data = await asyncio.wait_for(
                    self._client.read_gatt_char(FIRMWARE_VERSION_CHAR),
                    timeout=5.0,
                )
                # Decode BCD: each nibble is a separate version component
                self._firmware_version = ".".join(
                    str((fw_data[i // 2] >> (4 if i % 2 == 0 else 0)) & 0x0F)
                    for i in range(4)
                )
                _LOGGER.debug("Firmware version: %s", self._firmware_version)
            except (TimeoutError, BleakError) as exc:
                _LOGGER.debug("Failed to read firmware version: %s", exc)

            self.connected = True
            _LOGGER.debug("Connection setup complete for %s", self._ble_device.address)
            return True

    def stop_diagnostics(self) -> None:
        """Suppress diagnostic reads during engine shutdown sequence."""
        _LOGGER.debug("Suppressing diagnostic reads for shutdown sequence")
        self._shutting_down = True

    async def disconnect(self) -> bool:
        """Disconnect from the generator.

        Sets shutdown flag to stop in-progress operations, then waits
        for the lock to ensure any pending operations complete cleanly.
        """
        _LOGGER.debug("Disconnect requested, setting shutdown flag")
        self._shutting_down = True

        # Wait for any in-progress operations to complete
        _LOGGER.debug("Waiting for lock to ensure pending operations complete")
        async with self._lock:
            _LOGGER.debug("Lock acquired, proceeding with disconnect")
            if self._client:
                try:
                    if self._client.is_connected:
                        _LOGGER.debug("Stopping diagnostic response notifications")
                        try:
                            await self._client.stop_notify(DIAGNOSTIC_RESPONSE_CHAR)
                        except Exception as exc:
                            _LOGGER.debug(
                                "Error stopping diagnostic notifications: %s", exc
                            )

                        _LOGGER.debug("Stopping engine drive status notifications")
                        try:
                            await self._client.stop_notify(ENGINE_STATUS_CHAR)
                        except Exception as exc:
                            _LOGGER.debug(
                                "Error stopping engine status notifications: %s", exc
                            )

                        # Brief pause to let any final notifications process
                        await asyncio.sleep(0.1)

                        _LOGGER.debug("Disconnecting BLE client")
                        await self._client.disconnect()
                        _LOGGER.debug("BLE client disconnected")
                    else:
                        _LOGGER.debug("Client already disconnected, cleaning up")
                except Exception as exc:
                    _LOGGER.debug("Disconnect error: %s", exc)
                finally:
                    self._client = None
            else:
                _LOGGER.debug("No client to disconnect")

        self.connected = False
        _LOGGER.debug("Disconnect complete")
        return True

    async def _read_engine_drive_status(self) -> None:
        """Read and parse ENGINE_DRIVE_STATUS characteristic."""
        if not self._client or not self._client.is_connected:
            return
        try:
            data = await asyncio.wait_for(
                self._client.read_gatt_char(ENGINE_STATUS_CHAR),
                timeout=1.0,
            )
            if len(data) >= 4:
                self._engine_event = data[0]
                self._engine_running = bool(data[1])
                self._engine_error = data[2]
                self._output_voltage = data[3]
                _LOGGER.debug(
                    "Engine drive status read: event=%d, running=%s, error=%d, voltage=%d",
                    self._engine_event,
                    self._engine_running,
                    self._engine_error,
                    self._output_voltage,
                )
        except (BleakError, TimeoutError) as exc:
            _LOGGER.debug("Failed to read engine drive status: %s", exc)

    async def get_devices(
        self, enabled_categories: set[DiagnosticCategory] | None = None
    ) -> list[Device]:
        """Get all device states.

        Args:
            enabled_categories: Set of diagnostic categories to read. If None,
                reads all categories. Categories not in this set will be skipped,
                and their corresponding devices will have default values.
        """
        if self._shutting_down:
            _LOGGER.debug("Skipping get_devices: shutting down")
            raise APIConnectionError("API is shutting down")

        # Default to all categories if not specified
        if enabled_categories is None:
            enabled_categories = set(DiagnosticCategory)

        try:
            # Pre-fetch warning/fault data for binary sensors (only if enabled).
            # Register addresses and widths are per-ECU; the EM series (Z23W)
            # has no warning/fault tables and skips these reads entirely.
            if DiagnosticCategory.WARNINGS_FAULTS in enabled_categories:
                profile = self._engine_profile()

                if profile.warning_registers:
                    warning_bytes = b"".join(
                        [
                            await self._read_diagnostic(group, pos)
                            for group, pos in profile.warning_registers
                        ]
                    )
                    self._warnings_raw = int.from_bytes(warning_bytes, "big")
                else:
                    self._warnings_raw = 0
                if self._shutting_down:
                    raise APIConnectionError("API is shutting down")

                if profile.fault_registers:
                    fault_bytes = b"".join(
                        [
                            await self._read_diagnostic(group, pos)
                            for group, pos in profile.fault_registers
                        ]
                    )
                    self._faults_raw = int.from_bytes(fault_bytes, "big")
                else:
                    self._faults_raw = 0
                _LOGGER.debug(
                    "Warnings/faults read: warnings=0x%X, faults=0x%X",
                    self._warnings_raw,
                    self._faults_raw,
                )
            else:
                _LOGGER.debug("Skipping warnings/faults read (category disabled)")

            if self._shutting_down:
                raise APIConnectionError("API is shutting down")

            # Read engine drive status
            await self._read_engine_drive_status()

            devices = []
            for device_type in DEVICE_TYPES:
                if self._shutting_down:
                    raise APIConnectionError("API is shutting down")
                devices.append(
                    Device(
                        device_id=1,
                        device_unique_id=f"{self.controller_name}_{device_type}",
                        device_type=device_type,
                        name=DEVICE_NAMES.get(device_type, str(device_type)),
                        state=await self._get_value(device_type, enabled_categories),
                    )
                )
            return devices
        except BleakError as exc:
            _LOGGER.debug("BLE error: %s", exc)
            self.connected = False
            raise APIConnectionError("BLE connection lost") from exc

    def _engine_profile(self) -> EngineProfile:
        """Return the diagnostic register map for this generator's ECU.

        Falls back to the Z44A (EU2200i) map for unknown models, preserving the
        integration's historical behavior before per-model maps existed.
        """
        spec = get_model_spec(self._model) if self._model else None
        unit = spec.engine_unit if spec else "Z44A"
        return ENGINE_PROFILES.get(unit, ENGINE_PROFILES["Z44A"])

    async def _get_value(
        self,
        device_type: DeviceType,
        enabled_categories: set[DiagnosticCategory],
    ) -> int | float | bool | str | None:
        """Get value for a device type.

        Args:
            device_type: The device type to get the value for.
            enabled_categories: Set of enabled diagnostic categories.
                If the device type's category is not enabled, returns a default value.

        Returns:
            The sensor value, or None if the value failed bounds checking
            (which will cause the sensor to report as unavailable).
        """
        # Check if this device type requires a diagnostic read
        required_category = DEVICE_TYPE_TO_DIAGNOSTIC.get(device_type)
        if required_category and required_category not in enabled_categories:
            _LOGGER.debug(
                "Skipping %s read (category %s disabled)",
                device_type,
                required_category,
            )
            # Return default values for skipped reads
            if device_type == DeviceType.ECO_MODE:
                return False
            return 0

        # Values sourced from the engine drive-status notification frame rather
        # than a diagnostic register read.
        match device_type:
            case DeviceType.ENGINE_EVENT:
                return self._engine_event
            case DeviceType.ENGINE_RUNNING:
                return self._engine_running
            case DeviceType.ENGINE_ERROR:
                return self._engine_error
            case DeviceType.OUTPUT_VOLTAGE:
                return self._output_voltage

        # Everything else is a register read decoded per the model's ECU map.
        spec = self._engine_profile().diagnostics.get(device_type)
        if spec is None:
            # Not exposed on this model's ECU (e.g. fuel on the EM series).
            return None

        data = b"".join(
            [await self._read_diagnostic(group, pos) for group, pos in spec.registers]
        )
        value = spec.decode(data)
        if value is None:
            _LOGGER.debug("%s: no data (sentinel), marking unavailable", device_type)
            return None
        if spec.bounds is not None and not (spec.bounds[0] <= value <= spec.bounds[1]):
            _LOGGER.warning(
                "%s value %s out of bounds %s, marking unavailable",
                device_type,
                value,
                spec.bounds,
            )
            return None
        _LOGGER.debug("%s: %s", device_type, value)
        return value

    def get_warning_bit(self, bit: int) -> bool:
        """Get the state of a warning bit."""
        return bool(self._warnings_raw & (1 << bit))

    def get_fault_bit(self, bit: int) -> bool:
        """Get the state of a fault bit."""
        return bool(self._faults_raw & (1 << bit))

    async def engine_stop(self, max_attempts: int = 3) -> bool:
        """Stop the generator engine.

        Sends the stop command repeatedly until the connection drops
        (indicating the generator shut off) or max attempts reached.

        Args:
            max_attempts: Number of times to send the stop command (default 3).
        """
        if not self._client or not self._client.is_connected:
            _LOGGER.error("Cannot stop engine: not connected")
            return False

        attempts = 0

        while attempts < max_attempts:
            try:
                await asyncio.wait_for(
                    self._client.write_gatt_char(
                        ENGINE_CONTROL_CHAR, bytearray([0x00])
                    ),
                    timeout=1.0,
                )
                attempts += 1
                await asyncio.sleep(0.1)
            except TimeoutError:
                # Write timed out - generator likely shut off
                _LOGGER.debug(
                    "Engine stop: write timed out after %d attempts (generator shut off)",
                    attempts,
                )
                self.connected = False
                return True
            except Exception:
                # Connection dropped - generator likely shut off
                _LOGGER.debug(
                    "Engine stop: connection dropped after %d attempts (generator shut off)",
                    attempts,
                )
                self.connected = False
                return True

        _LOGGER.debug(
            "Engine stop command sent (%d attempts, connection still active)", attempts
        )
        self._shutting_down = False
        return True

    async def engine_start(self) -> bool:
        """Start the generator engine (only for models with remote start support).

        Writes [0x01] to ENGINE_CONTROL_CHAR to start the engine.
        """
        if not self._client or not self._client.is_connected:
            _LOGGER.error("Cannot start engine: not connected")
            return False

        # Check if model supports remote start
        model_spec = get_model_spec(self._model) if self._model else None
        if not model_spec or not model_spec.remote_start:
            _LOGGER.error(
                "Cannot start engine: model %s does not support remote start",
                self._model or "Unknown",
            )
            return False

        try:
            await asyncio.wait_for(
                self._client.write_gatt_char(ENGINE_CONTROL_CHAR, bytearray([0x01])),
                timeout=5.0,
            )
            _LOGGER.info("Engine start command sent")
            return True
        except TimeoutError as exc:
            _LOGGER.error("Engine start command timed out: %s", exc)
            return False
        except BleakError as exc:
            _LOGGER.error("Engine start command failed: %s", exc)
            return False

    async def set_eco_mode(self, enabled: bool) -> bool:
        """Set the ECO mode state (only for models with ECO control support).

        Sends a function command via Generator Data Service:
        - Function 0x1027: Enable ECO mode
        - Function 0x1028: Disable ECO mode

        Args:
            enabled: True to enable ECO mode, False to disable.

        Returns:
            True if the command was sent successfully.
        """
        if not self._client or not self._client.is_connected:
            _LOGGER.error("Cannot set ECO mode: not connected")
            return False

        # Check if model supports ECO control
        model_spec = get_model_spec(self._model) if self._model else None
        if not model_spec or not model_spec.eco_control:
            _LOGGER.error(
                "Cannot set ECO mode: model %s does not support ECO control",
                self._model or "Unknown",
            )
            return False

        func_code = FUNC_START_ECO if enabled else FUNC_STOP_ECO

        # Build 14-byte function command packet
        # Format: [0x01, func_hi, func_lo, 0x00 x 11]
        packet = bytearray(14)
        packet[0] = 0x01  # Command type
        packet[1] = (func_code >> 8) & 0xFF  # Function code high byte
        packet[2] = func_code & 0xFF  # Function code low byte
        # Bytes 3-13 are parameter bytes (all zeros for ECO mode)

        try:
            await asyncio.wait_for(
                self._client.write_gatt_char(GENERATOR_DATA_REQUEST_CHAR, packet),
                timeout=5.0,
            )
            _LOGGER.info("ECO mode %s command sent", "enable" if enabled else "disable")
            return True
        except TimeoutError as exc:
            _LOGGER.error("ECO mode command timed out: %s", exc)
            return False
        except BleakError as exc:
            _LOGGER.error("ECO mode command failed: %s", exc)
            return False

    async def change_password(
        self,
        new_password: str,
        permission: Permission = Permission.OWNER,
        enable_guest: bool = False,
    ) -> bool:
        """Change the owner or guest password on the generator.

        NOTE: This is implemented at the protocol level but is not yet exposed to
        users through any Home Assistant service or entity. It is unverified
        against real hardware. A failed change can leave the stored credential out
        of sync with the device, so callers must confirm the new password works
        before persisting it. Do not enable user access without that safeguard.

        Writes a 9-byte frame to the change-password characteristic. Byte 0 is the
        change flag (owner / guest / guest-with-validity); bytes 1-8 are the new
        password as ASCII, zero-padded.

        Args:
            new_password: The new password to set.
            permission: OWNER to change the owner password, GUEST for the guest.
            enable_guest: When changing the guest password, also enable guest
                validity (ignored for owner changes).

        Returns:
            True if the change frame was written successfully.
        """
        if not self._client or not self._client.is_connected:
            _LOGGER.error("Cannot change password: not connected")
            return False

        if permission == Permission.OWNER:
            flag = ChangePasswordFlag.OWNER
        elif enable_guest:
            flag = ChangePasswordFlag.GUEST_WITH_VALIDITY
        else:
            flag = ChangePasswordFlag.GUEST

        frame = build_change_password_frame(flag, new_password)
        async with self._lock:
            try:
                await asyncio.wait_for(
                    self._client.write_gatt_char(CHANGE_PASSWORD_CHAR, frame),
                    timeout=5.0,
                )
                _LOGGER.info("Password change command sent (%s)", permission.name)
                return True
            except TimeoutError as exc:
                _LOGGER.error("Password change timed out: %s", exc)
                return False
            except BleakError as exc:
                _LOGGER.error("Password change failed: %s", exc)
                return False


# CAN message IDs for Push architecture (EU3200i)
CAN_ECU_STATUS = 0x312
CAN_INV_INFO = 0x332
CAN_INV_INFO2 = 0x352
CAN_ECU_INFO_ETC = 0x362
CAN_OUTPUT_SETTING = 0x5D2
CAN_ECU_ERROR = 0x3A2
CAN_INV_ERROR = 0x3B2
CAN_BT_ERROR = 0x3A5

# CAN IDs to actively request after starting the stream so the generator reports
# each metric's current value (it does not always emit them unprompted).
STATUS_REQUEST_CAN_IDS: tuple[int, ...] = (
    0x102,  # insufficient oil
    CAN_ECU_STATUS,  # engine mode / eco
    0x322,  # inverter status
    CAN_INV_INFO,  # power / voltage / current
    0x342,  # ecu info
    CAN_INV_INFO2,  # engine hours
    CAN_ECU_INFO_ETC,  # fuel
    CAN_OUTPUT_SETTING,  # output voltage setting
)

# Function command codes for Push architecture
FUNC_ENGINE_STOP = 0x0402

# Voltage setting mapping for EU3200i
VOLTAGE_SETTINGS: dict[int, int] = {
    1: 100,
    2: 110,
    3: 115,
    4: 120,
    5: 220,
    6: 230,
    7: 240,
}


class PushAPI(GeneratorAPIProtocol):
    """Honda Generator BLE API for Push architecture.

    Uses continuous CAN data stream for EU3200i. Data is pushed from the generator
    rather than polled, providing real-time updates.
    """

    def __init__(
        self,
        ble_device,
        pwd: str,
        on_data_update: "Callable[[dict], None] | None" = None,
    ) -> None:
        """Initialize the Push API.

        Args:
            ble_device: The BLE device to connect to.
            pwd: The authentication password.
            on_data_update: Callback invoked when new data is received from the stream.
        """
        self._ble_device = ble_device
        self._client: BleakClient | None = None
        self._lock = asyncio.Lock()
        self.pwd = pwd
        self._connected: bool = False
        self._shutting_down: bool = False
        self._stream_active: bool = False
        self._on_data_update = on_data_update

        # Device identification
        self._serial: str | None = None
        self._model: str | None = None
        self._firmware_version: str | None = None

        # Cached state from CAN data stream
        self._state: dict = {
            "engine_mode": 0,
            "eco_status": False,
            "power_watts": 0,
            "voltage": 0,
            "current": 0.0,
            "runtime_hours": 0,
            "fuel_ml": 0,
            "fuel_remaining_min": 0,
            "fuel_level_discrete": 0,
            "voltage_setting": 0,
            "ecu_errors": [],
            "inv_errors": [],
            "bt_errors": [],
        }

        # Response queue for synchronous operations
        self._response_queue: asyncio.Queue = asyncio.Queue()

    @property
    def connected(self) -> bool:
        """Return whether the API is connected."""
        return self._connected

    @connected.setter
    def connected(self, value: bool) -> None:
        """Set the connected state."""
        self._connected = value

    @property
    def controller_name(self) -> str:
        """Return the controller address."""
        return self._ble_device.address

    @property
    def serial(self) -> str | None:
        """Return the generator serial number."""
        return self._serial

    @property
    def model(self) -> str | None:
        """Return the generator model name."""
        return self._model

    @property
    def firmware_version(self) -> str | None:
        """Return the generator firmware version."""
        return self._firmware_version

    def _on_disconnect(self, _client: BleakClient) -> None:
        """Handle BLE disconnection callback."""
        if self._shutting_down:
            _LOGGER.debug(
                "Push API: BLE device disconnected (expected - shutting down)"
            )
        else:
            _LOGGER.debug(
                "Push API: BLE device disconnected unexpectedly from %s",
                self._ble_device.address,
            )
        self._connected = False
        self._stream_active = False

    def _handle_data_response(
        self, _sender: BleakGATTCharacteristic, data: bytearray
    ) -> None:
        """Handle a data-response notification (01B60003)."""
        self._dispatch_frame(data, 4)

    def _handle_can_data(
        self, _sender: BleakGATTCharacteristic, data: bytearray
    ) -> None:
        """Handle a CAN data-drip notification (01B60004)."""
        self._dispatch_frame(data, 3)

    def _handle_error_warning(
        self, _sender: BleakGATTCharacteristic, data: bytearray
    ) -> None:
        """Handle an error/warning notification (01B60005).

        This channel also carries periodic status frames, so it is parsed the
        same way as the data-drip channel.
        """
        self._dispatch_frame(data, 3)

    def _dispatch_frame(self, data: bytearray, id_offset: int) -> None:
        """Parse a generator-data frame and notify the state callback.

        Frame layout: the 16-bit CAN ID is big-endian at byte ``id_offset`` (3 on
        the data-drip and error/warning channels, 4 on the request-response
        channel), and the value is carried in the last 8 bytes of the frame.
        """
        if len(data) < id_offset + 2:
            return
        can_id = int.from_bytes(data[id_offset : id_offset + 2], "big")
        payload = bytes(data[-8:])
        _LOGGER.debug(
            "Push API: data frame ID=0x%03X payload=%s", can_id, payload.hex()
        )
        self._parse_can_message(can_id, payload)
        if self._on_data_update:
            self._on_data_update(self._state.copy())

    def _parse_can_message(self, can_id: int, payload: bytes) -> None:
        """Parse a CAN message and update internal state."""
        if len(payload) < 2:
            return

        if can_id == CAN_ECU_STATUS:
            # ECU_STATUS: engine_mode (byte 0), eco_status (byte 2)
            if len(payload) >= 1:
                self._state["engine_mode"] = payload[0]
            if len(payload) >= 3:
                # ECO is active when byte 2 is 0 or 2
                self._state["eco_status"] = payload[2] in (0, 2)

        elif can_id == CAN_INV_INFO:
            # INV_INFO: power (bytes 0-1), voltage (bytes 2-3), current (bytes 4-5)
            if len(payload) >= 2:
                self._state["power_watts"] = struct.unpack(">H", payload[0:2])[0]
            if len(payload) >= 4:
                self._state["voltage"] = struct.unpack(">H", payload[2:4])[0]
            if len(payload) >= 6:
                raw_current = struct.unpack(">H", payload[4:6])[0]
                self._state["current"] = raw_current / 500.0

        elif can_id == CAN_INV_INFO2:
            # INV_INFO2: engine_hours (bytes 4-5)
            if len(payload) >= 6:
                self._state["runtime_hours"] = struct.unpack(">H", payload[4:6])[0]

        elif can_id == CAN_ECU_INFO_ETC:
            # ECU_INFO_ETC: fuel_ml (0-1), fuel_remains_min (2-3), fuel_level_discrete (5)
            if len(payload) >= 2:
                self._state["fuel_ml"] = struct.unpack(">H", payload[0:2])[0]
            if len(payload) >= 4:
                self._state["fuel_remaining_min"] = struct.unpack(">H", payload[2:4])[0]
            if len(payload) >= 6:
                self._state["fuel_level_discrete"] = payload[5]

        elif can_id == CAN_OUTPUT_SETTING:
            # OUTPUT_SETTING: voltage_setting (byte 0)
            if len(payload) >= 1:
                setting = payload[0]
                self._state["voltage_setting"] = VOLTAGE_SETTINGS.get(setting, 0)

        elif can_id == CAN_ECU_ERROR:
            # ECU error codes
            self._state["ecu_errors"] = self._parse_error_bytes(payload)

        elif can_id == CAN_INV_ERROR:
            # Inverter error codes
            self._state["inv_errors"] = self._parse_error_bytes(payload)

        elif can_id == CAN_BT_ERROR:
            # Bluetooth unit error codes
            self._state["bt_errors"] = self._parse_error_bytes(payload)

    @staticmethod
    def _parse_error_bytes(payload: bytes) -> list[int]:
        """Parse error code bytes into a list of active error bits."""
        errors = []
        for byte_idx, byte_val in enumerate(payload):
            for bit_idx in range(8):
                if byte_val & (1 << bit_idx):
                    errors.append(byte_idx * 8 + bit_idx)
        return errors

    async def connect(self) -> bool:
        """Connect to the generator and start the data stream."""
        if self._shutting_down:
            _LOGGER.debug("Push API: Connect aborted - shutting down")
            return False

        async with self._lock:
            if self._shutting_down:
                return False

            # === BLE Connection ===
            if self._client is None or not self._client.is_connected:
                _LOGGER.debug(
                    "Push API: Initiating connection to %s",
                    self._ble_device.address,
                )
                try:
                    self._client = await establish_connection(
                        BleakClient,
                        self._ble_device,
                        self._ble_device.address,
                        disconnected_callback=self._on_disconnect,
                        max_attempts=3,
                    )
                    _LOGGER.debug(
                        "Push API: Connected to %s",
                        self._ble_device.address,
                    )
                except TimeoutError as exc:
                    _LOGGER.debug("Push API: Connection timeout: %s", exc)
                    self._client = None
                    raise APIConnectionError("Connection timeout") from exc
                except BleakError as exc:
                    _LOGGER.debug("Push API: Connection failed: %s", exc)
                    self._client = None
                    raise APIConnectionError(f"Connection failed: {exc}") from exc

            if self._shutting_down:
                return False

            # === Pair ===
            _LOGGER.debug(
                "Push API: Attempting BLE pairing with %s",
                self._ble_device.address,
            )
            try:
                await self._client.pair()
                _LOGGER.debug(
                    "Push API: Pairing completed with %s",
                    self._ble_device.address,
                )
            except Exception as exc:
                _LOGGER.debug(
                    "Push API: Pairing skipped (may already be paired): %s", exc
                )

            if self._shutting_down:
                return False

            # === Subscribe to pre-auth indications ===
            # Data Response and Error/Warning are subscribed before auth; the
            # generator delivers these without requiring an unlock first.
            _LOGGER.debug("Push API: Subscribing to pre-auth notifications")
            try:
                await self._client.start_notify(
                    GENERATOR_DATA_RESPONSE_CHAR,
                    self._handle_data_response,
                )
                await self._client.start_notify(
                    GENERATOR_ERROR_WARNING_CHAR,
                    self._handle_error_warning,
                )
            except BleakError as exc:
                _LOGGER.error("Push API: Failed to subscribe to notifications: %s", exc)
                raise APIConnectionError(f"Notification setup failed: {exc}") from exc

            if self._shutting_down:
                return False

            # === Authenticate via BT Unit Service ===
            # Two-step: an all-zero priming frame followed by the owner unlock
            # frame. Authenticate exactly once - the generator disables commanding
            # after ~10 wrong password attempts.
            _LOGGER.debug("Push API: Authenticating")
            try:
                await asyncio.wait_for(
                    self._client.write_gatt_char(
                        BT_AUTH_CHAR, bytearray(UNLOCK_FRAME_LEN)
                    ),
                    timeout=5.0,
                )
                await asyncio.wait_for(
                    self._client.write_gatt_char(
                        BT_AUTH_CHAR, build_unlock_frame(Permission.OWNER, self.pwd)
                    ),
                    timeout=5.0,
                )
                _LOGGER.debug("Push API: Authentication sent")
            except TimeoutError as exc:
                _LOGGER.error("Push API: Authentication timed out: %s", exc)
                raise APIConnectionError("Authentication timed out") from exc
            except BleakError as exc:
                _LOGGER.error("Push API: Authentication failed: %s", exc)
                raise APIConnectionError(f"Authentication failed: {exc}") from exc

            if self._shutting_down:
                return False

            # === Subscribe to CAN data drip and start stream ===
            # The CAN data drip requires a successful unlock, so we subscribe to it
            # only after authentication.
            _LOGGER.debug("Push API: Starting data stream")
            try:
                await self._client.start_notify(
                    GENERATOR_CAN_DATA_CHAR,
                    self._handle_can_data,
                )
                await self._start_data_stream()
            except BleakError as exc:
                _LOGGER.error("Push API: Failed to start data stream: %s", exc)
                raise APIConnectionError(f"Data stream start failed: {exc}") from exc
            except Exception as exc:
                _LOGGER.error("Push API: Failed to start data stream: %s", exc)
                raise APIConnectionError(f"Data stream start failed: {exc}") from exc

            if self._shutting_down:
                return False

            # === Read serial number (must pause stream first) ===
            _LOGGER.debug("Push API: Reading serial number")
            try:
                async with self._with_stream_paused():
                    serial_data = await asyncio.wait_for(
                        self._client.read_gatt_char(BT_SERIAL_CHAR),
                        timeout=5.0,
                    )
                    # Serial is ASCII string (e.g., "EBKJ-1234567"), strip null padding
                    self._serial = serial_data.decode().rstrip("\x00")
                    self._model = self.get_model_from_serial(self._serial)
                    _LOGGER.debug(
                        "Push API: Serial: %s, Model: %s",
                        self._serial,
                        self._model,
                    )
            except (TimeoutError, BleakError) as exc:
                if _is_permission_error(exc):
                    # The serial read is gated behind a successful unlock; a
                    # permission error means the password was rejected.
                    _LOGGER.debug(
                        "Push API: Serial read rejected (unlock failed): %s", exc
                    )
                    raise APIAuthError("Incorrect password") from exc
                _LOGGER.warning("Push API: Failed to read serial number: %s", exc)
                # Genuine transient read failure - fall back to defaults
                self._model = "EU3200i"
                self._serial = "Unknown"

            # Ask the generator to report each metric's current value.
            await self._request_status_values()

            self._connected = True
            _LOGGER.debug("Push API: Connection complete")
            return True

    @staticmethod
    def _status_request(can_id: int) -> bytearray:
        """Build a status-request command for a CAN ID."""
        packet = bytearray(14)
        packet[0] = 0x02  # status request
        packet[1] = 0x08
        packet[4] = (can_id >> 8) & 0xFF
        packet[5] = can_id & 0xFF
        return packet

    async def _request_status_values(self) -> None:
        """Request a one-shot report of each metric value.

        The generator does not always emit every metric on the stream on its own,
        so we explicitly request each one; replies arrive on the response channel
        and are parsed like stream frames.
        """
        if not self._client or not self._client.is_connected:
            return
        for can_id in STATUS_REQUEST_CAN_IDS:
            try:
                await asyncio.wait_for(
                    self._client.write_gatt_char(
                        GENERATOR_DATA_REQUEST_CHAR, self._status_request(can_id)
                    ),
                    timeout=5.0,
                )
            except (TimeoutError, BleakError) as exc:
                _LOGGER.debug("Push API: status request 0x%03X failed: %s", can_id, exc)

    async def _start_data_stream(self) -> None:
        """Start the CAN data stream.

        Sends command [0x03, 0x01, 0x00...] to GENERATOR_DATA_REQUEST_CHAR.
        """
        if not self._client or not self._client.is_connected:
            raise APIConnectionError("Not connected")

        # Build start stream command: [0x03, 0x01, 0x00 x 12]
        packet = bytearray(14)
        packet[0] = 0x03  # Command type: stream control
        packet[1] = 0x01  # Start stream

        await asyncio.wait_for(
            self._client.write_gatt_char(GENERATOR_DATA_REQUEST_CHAR, packet),
            timeout=5.0,
        )
        self._stream_active = True
        _LOGGER.debug("Push API: Data stream started")

    async def _stop_data_stream(self) -> None:
        """Stop the CAN data stream.

        Sends command [0x04, 0x00, 0x00...] to GENERATOR_DATA_REQUEST_CHAR.
        """
        if not self._client or not self._client.is_connected:
            return

        # Build stop stream command: [0x04, 0x00, 0x00 x 12]
        packet = bytearray(14)
        packet[0] = 0x04  # Command type: stream control
        packet[1] = 0x00  # Stop stream

        try:
            await asyncio.wait_for(
                self._client.write_gatt_char(GENERATOR_DATA_REQUEST_CHAR, packet),
                timeout=2.0,
            )
            self._stream_active = False
            _LOGGER.debug("Push API: Data stream stopped")
        except Exception as exc:
            _LOGGER.warning("Push API: Failed to stop data stream: %s", exc)
            # Continue anyway - we'll force the command through

    @asynccontextmanager
    async def _with_stream_paused(self) -> AsyncIterator[None]:
        """Context manager to pause the data stream for control operations."""
        was_active = self._stream_active
        if was_active:
            await self._stop_data_stream()
            # Brief pause to let stream stop
            await asyncio.sleep(0.1)
        try:
            yield
        finally:
            # Resume unless we're tearing down. We must NOT gate this on
            # self._connected: during the initial connect the serial-number read
            # pauses the stream before self._connected is set, so that guard left
            # the stream stopped and no CAN data ever arrived.
            if was_active and not self._shutting_down:
                try:
                    await self._start_data_stream()
                except Exception as exc:
                    _LOGGER.warning("Push API: Failed to restart data stream: %s", exc)

    async def disconnect(self) -> bool:
        """Disconnect from the generator."""
        _LOGGER.debug("Push API: Disconnect requested")
        self._shutting_down = True

        async with self._lock:
            if self._client:
                try:
                    # Stop data stream first
                    if self._stream_active:
                        await self._stop_data_stream()

                    if self._client.is_connected:
                        _LOGGER.debug("Push API: Stopping notifications")
                        try:
                            await self._client.stop_notify(GENERATOR_DATA_RESPONSE_CHAR)
                            await self._client.stop_notify(GENERATOR_CAN_DATA_CHAR)
                            await self._client.stop_notify(GENERATOR_ERROR_WARNING_CHAR)
                        except Exception as exc:
                            _LOGGER.debug(
                                "Push API: Error stopping notifications: %s", exc
                            )

                        await asyncio.sleep(0.1)
                        _LOGGER.debug("Push API: Disconnecting")
                        await self._client.disconnect()
                except Exception as exc:
                    _LOGGER.debug("Push API: Disconnect error: %s", exc)
                finally:
                    self._client = None

        self._connected = False
        _LOGGER.debug("Push API: Disconnect complete")
        return True

    async def get_devices(
        self, enabled_categories: set[DiagnosticCategory] | None = None
    ) -> list[Device]:
        """Get all device states from cached stream data.

        For Push architecture, this returns the cached state from the CAN data stream.
        No blocking reads are performed.
        """
        if self._shutting_down:
            raise APIConnectionError("API is shutting down")

        devices = []
        controller_name = self.controller_name

        # Calculate fuel level percentage from mL using tank capacity
        fuel_ml = self._state["fuel_ml"]
        fuel_level_percent: int | None = None
        if fuel_ml is not None:
            model_spec = get_model_spec(self._model) if self._model else None
            if model_spec and model_spec.fuel_tank_liters > 0:
                fuel_level_percent = min(
                    round((fuel_ml / (model_spec.fuel_tank_liters * 1000)) * 100), 100
                )

        # Map internal state to device types
        device_values: dict[DeviceType, int | float | bool | None] = {
            DeviceType.RUNTIME_HOURS: self._state["runtime_hours"],
            DeviceType.CURRENT: self._state["current"],
            DeviceType.POWER: self._state["power_watts"],
            DeviceType.ECO_MODE: self._state["eco_status"],
            DeviceType.ENGINE_RUNNING: self._state["engine_mode"] > 0,
            DeviceType.OUTPUT_VOLTAGE: self._state["voltage"],
            DeviceType.FUEL_LEVEL: fuel_level_percent,
            DeviceType.FUEL_VOLUME_ML: fuel_ml,
            DeviceType.FUEL_REMAINS_LEVEL: self._state["fuel_level_discrete"],
            DeviceType.FUEL_REMAINING_TIME: self._state["fuel_remaining_min"],
            DeviceType.OUTPUT_VOLTAGE_SETTING: self._state["voltage_setting"],
        }

        for device_type in DEVICE_TYPES_PUSH:
            devices.append(
                Device(
                    device_id=1,
                    device_unique_id=f"{controller_name}_{device_type}",
                    device_type=device_type,
                    name=DEVICE_NAMES.get(device_type, str(device_type)),
                    state=device_values.get(device_type),
                )
            )

        return devices

    async def engine_stop(self, max_attempts: int = 3) -> bool:
        """Stop the generator engine.

        Pauses the data stream, sends the function command, then resumes the stream.
        max_attempts is accepted for protocol compatibility but unused (Push sends
        a single function command rather than retrying like the Poll architecture).
        """
        if not self._client or not self._client.is_connected:
            _LOGGER.error("Push API: Cannot stop engine - not connected")
            return False

        async with self._with_stream_paused():
            # Build function command: [0x01, func_hi, func_lo, 0x00 x 11]
            packet = bytearray(14)
            packet[0] = 0x01  # Command type: function
            packet[1] = (FUNC_ENGINE_STOP >> 8) & 0xFF
            packet[2] = FUNC_ENGINE_STOP & 0xFF

            try:
                await asyncio.wait_for(
                    self._client.write_gatt_char(GENERATOR_DATA_REQUEST_CHAR, packet),
                    timeout=5.0,
                )
                _LOGGER.info("Push API: Engine stop command sent")
                # Give the generator time to process
                await asyncio.sleep(0.5)
                return True
            except TimeoutError as exc:
                _LOGGER.error("Push API: Engine stop timed out: %s", exc)
                return False
            except BleakError as exc:
                _LOGGER.error("Push API: Engine stop failed: %s", exc)
                return False

    def get_warning_bit(self, bit: int) -> bool:
        """Get the state of a warning bit (from CAN error data)."""
        # For Push, warnings come from CAN error messages
        return bit in self._state.get("ecu_errors", [])

    def get_fault_bit(self, bit: int) -> bool:
        """Get the state of a fault bit (from CAN error data)."""
        # For Push, faults come from CAN error messages
        all_errors = (
            self._state.get("ecu_errors", [])
            + self._state.get("inv_errors", [])
            + self._state.get("bt_errors", [])
        )
        return bit in all_errors


class APIError(Exception):
    """Base exception for Honda Generator API errors."""


class APIAuthError(APIError):
    """Authentication error."""


class APIConnectionError(APIError):
    """Connection error."""


class APIReadError(APIError):
    """Diagnostic read failed after retries."""


# Backwards compatibility alias
API = PollAPI


def create_api(
    ble_device,
    pwd: str,
    architecture: Architecture = Architecture.POLL,
    on_engine_status_update: "Callable[[int, bool, int, int], None] | None" = None,
    on_data_update: "Callable[[dict], None] | None" = None,
) -> GeneratorAPIProtocol:
    """Factory function to create the appropriate API based on architecture.

    Args:
        ble_device: The BLE device to connect to.
        pwd: The authentication password.
        architecture: The communication architecture (POLL or PUSH).
        on_engine_status_update: Callback for engine status updates (Poll only).
        on_data_update: Callback for data updates (Push only).

    Returns:
        An API instance implementing GeneratorAPIProtocol.
    """
    if architecture == Architecture.PUSH:
        return PushAPI(ble_device, pwd, on_data_update=on_data_update)
    return PollAPI(ble_device, pwd, on_engine_status_update=on_engine_status_update)


def get_architecture_from_device_name(device_name: str | None) -> Architecture:
    """Determine the architecture from a BLE device name.

    Args:
        device_name: The BLE advertised name (4-letter serial prefix, e.g., "EBKJ").

    Returns:
        The detected architecture, defaulting to POLL if unknown.
    """
    if not device_name:
        return Architecture.POLL
    for prefix, arch in DEVICE_NAME_TO_ARCHITECTURE.items():
        if device_name.startswith(prefix):
            return arch
    return Architecture.POLL


def get_model_from_device_name(device_name: str | None) -> str | None:
    """Determine the model name from a BLE device name (the serial prefix).

    Args:
        device_name: The BLE advertised name (4-letter serial prefix, e.g., "EAMT").

    Returns:
        The model name, or None if the prefix is unknown.
    """
    if not device_name:
        return None
    for prefix, model in SERIAL_PREFIX_TO_MODEL.items():
        if device_name.startswith(prefix):
            return model
    return None

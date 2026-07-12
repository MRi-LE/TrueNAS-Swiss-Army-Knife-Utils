#!/usr/bin/env python3
"""
UGREEN DXP2800 LED controller research utility for TrueNAS SCALE.

Safety properties:
- Supports only the documented DXP2800 model.
- Dynamically requires exactly one Intel I801 SMBus adapter.
- Uses I2C_SLAVE, never I2C_SLAVE_FORCE.
- Refuses a loaded led_ugreen module or an existing kernel I2C client at 0x3a.
- Provides read-only probing by default.
- Restricts the first live write test to a journal-guarded power-LED RGB round trip.
- Uses only the Python standard library.

This project implements a community reverse-engineered protocol and is not
officially supported by UGREEN or iXsystems.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import datetime as dt
import errno
import fcntl
import json
import os
from pathlib import Path
import stat
import sys
import time
from dataclasses import dataclass
from typing import Iterator, Sequence


PROJECT_VERSION = "0.1.3"
SCHEMA_VERSION = 1
PACKET_FORMAT_VERSION = 1

EXPECTED_MODEL = "DXP2800"
EXPECTED_ADAPTER_PREFIX = "SMBus I801 adapter"
I2C_ADDRESS = 0x3A

LED_IDS = {
    "power": 0,
    "network": 1,
    "disk1": 2,
    "disk2": 3,
}
LED_NAMES = {value: key for key, value in LED_IDS.items()}

MODE_NAMES = {
    0: "off",
    1: "on",
    2: "blink",
    3: "breath",
}

OP_BRIGHTNESS = 0x01
OP_RGB = 0x02
OP_ON_OFF = 0x03
OP_BLINK = 0x04
OP_BREATH = 0x05
VALID_OPERATIONS = {
    OP_BRIGHTNESS,
    OP_RGB,
    OP_ON_OFF,
    OP_BLINK,
    OP_BREATH,
}

STATUS_BASE_REGISTER = 0x81
LAST_RESULT_REGISTER = 0x80
STATUS_LENGTH = 11
WRITE_PAYLOAD_LENGTH = 12

# Linux i2c-dev constants from include/uapi/linux/i2c*.h
I2C_SLAVE = 0x0703
I2C_FUNCS = 0x0705
I2C_SMBUS = 0x0720

I2C_SMBUS_READ = 1
I2C_SMBUS_WRITE = 0

I2C_SMBUS_BYTE_DATA = 2
I2C_SMBUS_I2C_BLOCK_DATA = 8

I2C_FUNC_SMBUS_READ_BYTE_DATA = 0x00080000
I2C_FUNC_SMBUS_READ_I2C_BLOCK = 0x04000000
I2C_FUNC_SMBUS_WRITE_I2C_BLOCK = 0x08000000

I2C_SMBUS_BLOCK_MAX = 32

ACKNOWLEDGEMENT = "I UNDERSTAND THIS WRITES THE LED CONTROLLER"


class UgreenError(RuntimeError):
    """Expected safety, protocol, validation, or hardware failure."""


def fail(message: str) -> "NoReturn":
    raise UgreenError(message)


class I2CSMBusData(ctypes.Union):
    _fields_ = [
        ("byte", ctypes.c_uint8),
        ("word", ctypes.c_uint16),
        ("block", ctypes.c_uint8 * (I2C_SMBUS_BLOCK_MAX + 2)),
    ]


class I2CSMBusIoctlData(ctypes.Structure):
    _fields_ = [
        ("read_write", ctypes.c_uint8),
        ("command", ctypes.c_uint8),
        ("size", ctypes.c_uint32),
        ("data", ctypes.POINTER(I2CSMBusData)),
    ]


@dataclass(frozen=True)
class LedStatus:
    led_id: int
    mode_value: int
    brightness: int
    red: int
    green: int
    blue: int
    total_period_ms: int
    on_period_ms: int
    checksum: int
    raw: bytes

    @property
    def led_name(self) -> str:
        return LED_NAMES.get(self.led_id, f"unknown-{self.led_id}")

    @property
    def mode(self) -> str:
        return MODE_NAMES[self.mode_value]

    @property
    def off_period_ms(self) -> int:
        return self.total_period_ms - self.on_period_ms

    @property
    def timing_consistent(self) -> bool:
        """
        Whether the reported timing fields form a representable blink/breath
        configuration. Timing bytes may be stale in plain on/off modes; an
        inconsistency is reported, never treated as a protocol failure.
        """
        return self.on_period_ms <= self.total_period_ms

    @property
    def rgb(self) -> tuple[int, int, int]:
        return self.red, self.green, self.blue

    def to_dict(self) -> dict[str, object]:
        return {
            "led": self.led_name,
            "led_id": self.led_id,
            "raw_status_hex": self.raw.hex(),
            "decoded": {
                "mode": self.mode,
                "mode_value": self.mode_value,
                "brightness": self.brightness,
                "rgb": list(self.rgb),
                "total_period_ms": self.total_period_ms,
                "on_period_ms": self.on_period_ms,
                "off_period_ms": self.off_period_ms,
                "timing_consistent": self.timing_consistent,
                "checksum": f"0x{self.checksum:04x}",
            },
        }


def require_root() -> None:
    if os.geteuid() != 0:
        fail("This hardware operation must run as root (use sudo).")


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii", errors="strict").strip()
    except (OSError, UnicodeError) as exc:
        fail(f"Cannot read {path}: {exc}")


def validate_model() -> str:
    model = read_text(Path("/sys/class/dmi/id/product_name"))
    if model != EXPECTED_MODEL:
        fail(f"Unsupported model {model!r}; expected {EXPECTED_MODEL!r}.")
    return model


def ensure_i2c_dev_available() -> None:
    if not Path("/sys/class/i2c-dev").is_dir():
        fail(
            "The i2c-dev interface is unavailable. Load the stock TrueNAS "
            "module first with: sudo modprobe i2c-dev"
        )


def discover_i801_bus() -> tuple[Path, str]:
    """Require exactly one userspace Intel I801 SMBus adapter."""
    ensure_i2c_dev_available()
    matches: list[tuple[Path, str]] = []

    for entry in sorted(Path("/sys/class/i2c-dev").glob("i2c-*")):
        candidates = (entry / "device" / "name", entry / "name")
        adapter_name: str | None = None

        for candidate in candidates:
            if candidate.is_file():
                try:
                    adapter_name = candidate.read_text(
                        encoding="ascii", errors="strict"
                    ).strip()
                except (OSError, UnicodeError):
                    adapter_name = None
                if adapter_name:
                    break

        if adapter_name and adapter_name.startswith(EXPECTED_ADAPTER_PREFIX):
            matches.append((Path("/dev") / entry.name, adapter_name))

    if not matches:
        fail("No Intel SMBus I801 userspace adapter was found.")

    if len(matches) != 1:
        description = ", ".join(f"{dev} ({name})" for dev, name in matches)
        fail(
            "Expected exactly one Intel SMBus I801 adapter, "
            f"but found {len(matches)}: {description}"
        )

    device, adapter_name = matches[0]

    try:
        mode = device.stat().st_mode
    except OSError as exc:
        fail(f"Cannot inspect {device}: {exc}")

    if not stat.S_ISCHR(mode):
        fail(f"Refusing non-character I2C path: {device}")

    return device, adapter_name


def reject_conflicting_driver(bus_device: Path) -> None:
    """Refuse concurrent kernel ownership of the UGREEN LED controller."""
    module_path = Path("/sys/module/led_ugreen")
    if module_path.exists():
        fail("Conflicting led_ugreen kernel module is loaded.")

    proc_modules = Path("/proc/modules")
    if proc_modules.is_file():
        modules = proc_modules.read_text(
            encoding="ascii", errors="replace"
        ).splitlines()
        if any(
            line and line.split(maxsplit=1)[0] == "led_ugreen"
            for line in modules
        ):
            fail("Conflicting led_ugreen module appears in /proc/modules.")

    bus_name = bus_device.name
    if not bus_name.startswith("i2c-"):
        fail(f"Unexpected I2C device name: {bus_name}")

    bus_number = bus_name.removeprefix("i2c-")
    client = Path("/sys/bus/i2c/devices") / f"{bus_number}-003a"

    if client.exists():
        device_name = "unknown"
        driver_name = "unbound"

        try:
            device_name = (client / "name").read_text(
                encoding="ascii", errors="replace"
            ).strip()
        except OSError:
            pass

        try:
            if (client / "driver").exists():
                driver_name = (client / "driver").resolve().name
        except OSError:
            driver_name = "unknown"

        fail(
            "I2C address 0x3a is already registered to the kernel: "
            f"name={device_name!r}, driver={driver_name!r}. "
            "Concurrent kernel/userspace control is refused."
        )


def current_boot_id() -> str:
    return read_text(Path("/proc/sys/kernel/random/boot_id"))


def utc_timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _validate_byte(value: int, name: str) -> None:
    if not isinstance(value, int) or not 0 <= value <= 0xFF:
        raise ValueError(f"{name} must be an integer in range 0..255")


def _validate_led_id(led_id: int) -> None:
    if led_id not in LED_NAMES:
        raise ValueError(f"Unsupported DXP2800 LED ID: {led_id}")


def build_write_packet(
    led_id: int,
    operation: int,
    params: Sequence[int],
) -> tuple[int, bytes]:
    """
    Build one documented 12-byte LED write payload.

    The checksum covers payload offsets 1..9. It deliberately excludes byte 0,
    which carries the LED ID. This is equivalent to the upstream implementation
    calculating the checksum with byte 0 set to zero and inserting the ID later.
    """
    _validate_led_id(led_id)

    if operation not in VALID_OPERATIONS:
        raise ValueError(f"Unsupported operation: 0x{operation:02x}")

    if len(params) != 4:
        raise ValueError("Exactly four parameter bytes are required")

    for index, value in enumerate(params):
        _validate_byte(value, f"params[{index}]")

    body = bytearray(
        [
            led_id,
            0xA0,
            0x01,
            0x00,
            0x00,
            operation,
            *params,
        ]
    )

    checksum = sum(body[1:10]) & 0xFFFF
    body.extend(checksum.to_bytes(2, "big"))

    if len(body) != WRITE_PAYLOAD_LENGTH:
        raise UgreenError("Internal packet-length error")

    return led_id, bytes(body)


def build_brightness_packet(led_id: int, brightness: int) -> tuple[int, bytes]:
    _validate_byte(brightness, "brightness")
    return build_write_packet(
        led_id, OP_BRIGHTNESS, (brightness, 0, 0, 0)
    )


def build_rgb_packet(
    led_id: int, red: int, green: int, blue: int
) -> tuple[int, bytes]:
    _validate_byte(red, "red")
    _validate_byte(green, "green")
    _validate_byte(blue, "blue")
    return build_write_packet(led_id, OP_RGB, (red, green, blue, 0))


def build_onoff_packet(led_id: int, enabled: bool) -> tuple[int, bytes]:
    # Source-verified polarity: 0 = off, 1 = on.
    return build_write_packet(led_id, OP_ON_OFF, (1 if enabled else 0, 0, 0, 0))


def _build_timing_packet(
    led_id: int,
    operation: int,
    on_ms: int,
    off_ms: int,
) -> tuple[int, bytes]:
    for value, name in ((on_ms, "on_ms"), (off_ms, "off_ms")):
        if not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")

    total_ms = on_ms + off_ms
    if total_ms > 0xFFFF or on_ms > 0xFFFF:
        raise ValueError("Timing values must fit in unsigned 16-bit fields")

    params = (
        (total_ms >> 8) & 0xFF,
        total_ms & 0xFF,
        (on_ms >> 8) & 0xFF,
        on_ms & 0xFF,
    )
    return build_write_packet(led_id, operation, params)


def build_blink_packet(
    led_id: int, on_ms: int, off_ms: int
) -> tuple[int, bytes]:
    return _build_timing_packet(led_id, OP_BLINK, on_ms, off_ms)


def build_breath_packet(
    led_id: int, on_ms: int, off_ms: int
) -> tuple[int, bytes]:
    return _build_timing_packet(led_id, OP_BREATH, on_ms, off_ms)


def parse_status(
    led_id: int,
    raw: bytes,
    *,
    require_nonzero_checksum: bool = True,
) -> LedStatus:
    _validate_led_id(led_id)

    if len(raw) != STATUS_LENGTH:
        raise UgreenError(
            f"Expected {STATUS_LENGTH} status bytes, received {len(raw)}"
        )

    calculated = sum(raw[:-2]) & 0xFFFF
    reported = int.from_bytes(raw[-2:], byteorder="big")

    if calculated != reported:
        raise UgreenError(
            "Status checksum mismatch: "
            f"calculated 0x{calculated:04x}, reported 0x{reported:04x}"
        )

    if require_nonzero_checksum and calculated == 0:
        raise UgreenError(
            "The status checksum is zero. This may be a legitimate all-zero "
            "state, but it is rejected as ambiguous during compatibility probing."
        )

    mode_value = raw[0]
    if mode_value not in MODE_NAMES:
        raise UgreenError(f"Unknown LED mode value: {mode_value}")

    total_period_ms = int.from_bytes(raw[5:7], "big")
    on_period_ms = int.from_bytes(raw[7:9], "big")

    # Upstream accepts any checksummed response with a recognized mode.
    # Timing bytes may be stale in plain on/off modes, so an inconsistent
    # on/total pair is surfaced via LedStatus.timing_consistent, not rejected.

    return LedStatus(
        led_id=led_id,
        mode_value=mode_value,
        brightness=raw[1],
        red=raw[2],
        green=raw[3],
        blue=raw[4],
        total_period_ms=total_period_ms,
        on_period_ms=on_period_ms,
        checksum=reported,
        raw=raw,
    )


def _expect_equal(actual: object, expected: object, test_name: str) -> None:
    """
    Explicit known-answer comparison.

    Deliberately not a bare `assert`: assertions are stripped under
    `python3 -O` / PYTHONOPTIMIZE, which would silently disable this
    pre-write safety gate in the executing process.
    """
    if actual != expected:
        raise UgreenError(
            f"Known-answer self-test failed: {test_name}: "
            f"expected {expected!r}, got {actual!r}"
        )


def run_known_answer_self_tests() -> list[str]:
    """Validate the exact packet builder and status decoder in this process."""
    passed: list[str] = []

    command, payload = build_onoff_packet(LED_IDS["power"], True)
    _expect_equal(command, 0x00, "power/on command register")
    _expect_equal(
        payload,
        bytes.fromhex("00 a0 01 00 00 03 01 00 00 00 00 a5"),
        "power/on packet",
    )
    passed.append("power/on packet")

    command, payload = build_onoff_packet(LED_IDS["network"], True)
    _expect_equal(command, 0x01, "network/on command register")
    _expect_equal(
        payload,
        bytes.fromhex("01 a0 01 00 00 03 01 00 00 00 00 a5"),
        "network/on checksum excludes LED ID",
    )
    passed.append("network/on checksum excludes LED ID")

    command, payload = build_rgb_packet(
        LED_IDS["disk1"], 0x12, 0x34, 0x56
    )
    _expect_equal(command, 0x02, "disk1/RGB command register")
    _expect_equal(
        payload,
        bytes.fromhex("02 a0 01 00 00 02 12 34 56 00 01 3f"),
        "disk1/RGB multi-parameter packet",
    )
    passed.append("disk1/RGB multi-parameter packet")

    sample = bytes.fromhex("02 b4 ff 00 ff 03 e8 01 90 04 30")
    status = parse_status(LED_IDS["power"], sample)
    _expect_equal(status.mode, "blink", "documented sample mode")
    _expect_equal(status.brightness, 180, "documented sample brightness")
    _expect_equal(status.rgb, (255, 0, 255), "documented sample RGB")
    _expect_equal(
        status.total_period_ms, 1000, "documented sample total period"
    )
    _expect_equal(status.on_period_ms, 400, "documented sample on period")
    _expect_equal(status.off_period_ms, 600, "documented sample off period")
    _expect_equal(status.checksum, 0x0430, "documented sample checksum")
    passed.append("documented status response")

    return passed


class I2CController:
    def __init__(self, device: Path, required_capabilities: int):
        self.device = device
        self.required_capabilities = required_capabilities
        self.fd: int | None = None
        self.libc = ctypes.CDLL(None, use_errno=True)

    def __enter__(self) -> "I2CController":
        try:
            self.fd = os.open(
                self.device,
                os.O_RDWR | os.O_CLOEXEC,
            )
        except OSError as exc:
            fail(f"Cannot open {self.device}: {exc}")

        try:
            functions = ctypes.c_ulong()
            self._ioctl_pointer(I2C_FUNCS, ctypes.byref(functions))

            missing = self.required_capabilities & ~functions.value
            if missing:
                fail(
                    "I2C adapter is missing required capabilities: "
                    f"required=0x{self.required_capabilities:08x}, "
                    f"available=0x{functions.value:08x}, "
                    f"missing=0x{missing:08x}"
                )

            try:
                self._ioctl_value(I2C_SLAVE, I2C_ADDRESS)
            except OSError as exc:
                if exc.errno == errno.EBUSY:
                    fail(
                        "I2C address 0x3a is busy or kernel-owned. "
                        "I2C_SLAVE_FORCE is intentionally not used."
                    )
                raise

            return self

        except BaseException:
            self.close()
            raise

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _require_fd(self) -> int:
        if self.fd is None:
            raise RuntimeError("I2C device is not open")
        return self.fd

    def _ioctl_pointer(self, request: int, pointer) -> None:
        fd = self._require_fd()
        ctypes.set_errno(0)
        result = self.libc.ioctl(
            fd,
            ctypes.c_ulong(request),
            pointer,
        )
        if result < 0:
            error_number = ctypes.get_errno()
            raise OSError(error_number, os.strerror(error_number))

    def _ioctl_value(self, request: int, value: int) -> None:
        fd = self._require_fd()
        ctypes.set_errno(0)
        result = self.libc.ioctl(
            fd,
            ctypes.c_ulong(request),
            ctypes.c_ulong(value),
        )
        if result < 0:
            error_number = ctypes.get_errno()
            raise OSError(error_number, os.strerror(error_number))

    def _smbus_access(
        self,
        read_write: int,
        command: int,
        size: int,
        data: I2CSMBusData,
    ) -> None:
        request = I2CSMBusIoctlData(
            read_write=read_write,
            command=command,
            size=size,
            data=ctypes.pointer(data),
        )
        self._ioctl_pointer(I2C_SMBUS, ctypes.byref(request))

    def read_i2c_block(self, command: int, length: int) -> bytes:
        if not 1 <= length <= I2C_SMBUS_BLOCK_MAX:
            raise ValueError("I2C block length must be in range 1..32")

        data = I2CSMBusData()
        data.block[0] = length

        self._smbus_access(
            I2C_SMBUS_READ,
            command,
            I2C_SMBUS_I2C_BLOCK_DATA,
            data,
        )

        # Fixed-length I2C block read: this is a kernel ABI sanity check,
        # not a controller-supplied count byte.
        length_field = int(data.block[0])
        if length_field != length:
            fail(
                "Unexpected kernel I2C block-length field: "
                f"{length_field}; expected {length}"
            )

        return bytes(data.block[1 : 1 + length])

    def write_i2c_block(self, command: int, payload: bytes) -> None:
        if not 1 <= len(payload) <= I2C_SMBUS_BLOCK_MAX:
            raise ValueError("I2C block payload must contain 1..32 bytes")

        data = I2CSMBusData()
        data.block[0] = len(payload)
        for index, value in enumerate(payload, start=1):
            data.block[index] = value

        self._smbus_access(
            I2C_SMBUS_WRITE,
            command,
            I2C_SMBUS_I2C_BLOCK_DATA,
            data,
        )

    def read_byte_data(self, command: int) -> int:
        data = I2CSMBusData()
        self._smbus_access(
            I2C_SMBUS_READ,
            command,
            I2C_SMBUS_BYTE_DATA,
            data,
        )
        return int(data.byte)


def read_led_status(
    controller: I2CController,
    led_id: int,
    *,
    require_nonzero_checksum: bool = True,
) -> LedStatus:
    raw = controller.read_i2c_block(
        STATUS_BASE_REGISTER + led_id,
        STATUS_LENGTH,
    )
    return parse_status(
        led_id,
        raw,
        require_nonzero_checksum=require_nonzero_checksum,
    )


def send_rgb(
    controller: I2CController,
    led_id: int,
    rgb: tuple[int, int, int],
) -> bytes:
    command, payload = build_rgb_packet(led_id, *rgb)
    controller.write_i2c_block(command, payload)
    return payload


def print_status(status: LedStatus) -> None:
    print(f"{status.led_name}:")
    print(f"  raw:        {status.raw.hex(' ')}")
    print(f"  mode:       {status.mode}")
    print(f"  brightness: {status.brightness}/255")
    print(f"  RGB:        {status.red}, {status.green}, {status.blue}")
    print(f"  cycle:      {status.total_period_ms} ms")
    print(f"  on:         {status.on_period_ms} ms")
    print(f"  off:        {status.off_period_ms} ms")
    if not status.timing_consistent:
        print(
            "  warning:    on-period exceeds total period; "
            "raw checksummed response retained"
        )
    print(f"  checksum:   0x{status.checksum:04x}")


JOURNAL_ROOT = Path("/mnt")


def _safe_state_directory(path: Path, *, root: Path = JOURNAL_ROOT) -> Path:
    """
    Validate a journal state directory and create only its final component.

    Validation happens before any filesystem mutation: an invalid path must
    not leave directories behind. The parent must already exist (the tool
    never builds ancestor chains as root), must resolve beneath the journal
    root even through symlinks, and both parent and leaf must be root-owned
    with safe permissions. The leaf must have mode exactly 0700 (enforced,
    and normalized after creation) because the journal authorizes recovery
    hardware writes.
    """
    if not path.is_absolute():
        fail(f"Journal directory must be an absolute path under {root}.")

    normalized = Path(os.path.normpath(os.fspath(path)))

    try:
        normalized.relative_to(root)
    except ValueError:
        fail(f"Journal directory must be lexically beneath {root}.")

    if normalized.name in {"", ".", ".."} or normalized == root:
        fail("Invalid journal directory name.")

    parent = normalized.parent

    try:
        resolved_parent = parent.resolve(strict=True)
    except OSError as exc:
        fail(f"Journal parent directory must already exist: {parent}: {exc}")

    try:
        resolved_parent.relative_to(root)
    except ValueError:
        fail(f"Journal parent resolves outside {root}: {resolved_parent}")

    parent_info = resolved_parent.stat()
    if parent_info.st_uid != 0:
        fail(f"Journal parent must be owned by root: {resolved_parent}")
    if parent_info.st_mode & 0o022:
        fail(
            "Journal parent must not be group- or world-writable: "
            f"{resolved_parent}"
        )

    resolved = resolved_parent / normalized.name

    try:
        info = resolved.lstat()
    except FileNotFoundError:
        created = False
        directory_fd = None
        try:
            os.mkdir(resolved, mode=0o700)
            created = True

            # Operate on the opened directory object rather than the path:
            # fchmod()/fstat() cannot be redirected by a path substitution,
            # and a failed normalization can be rolled back cleanly.
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW

            directory_fd = os.open(resolved, flags)
            os.fchmod(directory_fd, 0o700)
            info = os.fstat(directory_fd)
        except OSError as exc:
            if directory_fd is not None:
                os.close(directory_fd)
            if created:
                # Do not leave a half-configured directory behind, e.g.
                # when chmod is rejected by a Restricted NFSv4 ACL mode.
                try:
                    os.rmdir(resolved)
                except OSError:
                    pass
            fail(f"Cannot create journal directory {resolved}: {exc}")
        else:
            os.close(directory_fd)

    if stat.S_ISLNK(info.st_mode):
        fail(f"Journal directory must not be a symbolic link: {resolved}")

    if not stat.S_ISDIR(info.st_mode):
        fail(f"Journal path is not a directory: {resolved}")

    if info.st_uid != 0:
        fail(f"Journal directory must be owned by root: {resolved}")

    permissions = stat.S_IMODE(info.st_mode)
    if permissions != 0o700:
        fail(
            "Journal directory must have mode 0700: "
            f"{resolved} currently has {permissions:#05o}"
        )

    return resolved


def _existing_state_directory(path: Path, *, root: Path = JOURNAL_ROOT) -> Path:
    """Non-mutating validator for read-only journal display."""
    if not path.is_absolute():
        fail("Journal directory must be absolute.")

    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        fail(f"Cannot resolve journal directory: {exc}")

    try:
        resolved.relative_to(root)
    except ValueError:
        fail(f"Journal directory must be beneath {root}.")

    if not resolved.is_dir():
        fail(f"Journal path is not a directory: {resolved}")

    return resolved


def write_json_atomically(path: Path, document: dict[str, object]) -> None:
    # A low-level atomic writer must not silently create filesystem
    # structure, especially as root. Callers validate the directory first
    # via _safe_state_directory().
    if not path.parent.is_dir():
        fail(f"Journal parent does not exist: {path.parent}")

    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    payload = (
        json.dumps(document, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    fd = os.open(temporary, flags, 0o600)

    try:
        with os.fdopen(fd, "wb", closefd=True) as file:
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())

        os.replace(temporary, path)

        directory_fd = os.open(
            path.parent,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
        )
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    except BaseException:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def read_journal(path: Path) -> dict[str, object]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        fail(f"No pending journal exists at {path}")

    if stat.S_ISLNK(info.st_mode):
        fail(f"Refusing symbolic-link journal: {path}")

    if not stat.S_ISREG(info.st_mode):
        fail(f"Journal is not a regular file: {path}")

    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"Cannot read journal {path}: {exc}")

    if not isinstance(document, dict):
        fail("Journal root must be a JSON object")

    return document


def fsync_directory(path: Path) -> None:
    directory_fd = os.open(
        path,
        os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
    )
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


@contextlib.contextmanager
def controller_lock() -> Iterator[None]:
    lock_dir = Path("/run/ugreen-leds")
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    info = lock_dir.stat()
    if info.st_uid != 0 or info.st_mode & 0o022:
        fail(f"Unsafe lock-directory ownership or mode: {lock_dir}")

    lock_path = lock_dir / "controller.lock"
    flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    fd = os.open(lock_path, flags, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fail("Another cooperating UGREEN LED controller holds the lock.")

        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        os.fsync(fd)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def validate_write_acknowledgement(execute: bool, acknowledgement: str) -> None:
    if not execute:
        fail(
            "Write execution was not enabled. Re-run with --execute and the "
            "exact acknowledgement shown in --help."
        )
    if acknowledgement != ACKNOWLEDGEMENT:
        fail(
            "Acknowledgement mismatch. No hardware write was attempted."
        )


def parse_rgb(value: str) -> tuple[int, int, int]:
    normalized = value.strip().removeprefix("#")
    if len(normalized) != 6:
        raise argparse.ArgumentTypeError("RGB must contain exactly six hex digits")
    try:
        raw = bytes.fromhex(normalized)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("RGB must be hexadecimal") from exc
    return raw[0], raw[1], raw[2]


def preflight_hardware() -> tuple[str, Path, str]:
    require_root()
    model = validate_model()
    bus_device, adapter_name = discover_i801_bus()
    reject_conflicting_driver(bus_device)
    return model, bus_device, adapter_name


def required_read_capabilities() -> int:
    return I2C_FUNC_SMBUS_READ_I2C_BLOCK


def required_write_capabilities() -> int:
    return (
        I2C_FUNC_SMBUS_READ_I2C_BLOCK
        | I2C_FUNC_SMBUS_WRITE_I2C_BLOCK
        | I2C_FUNC_SMBUS_READ_BYTE_DATA
    )


def cmd_self_test(_args: argparse.Namespace) -> int:
    passed = run_known_answer_self_tests()
    print(f"UGREEN LED protocol self-test {PROJECT_VERSION}: PASS")
    for name in passed:
        print(f"  ✓ {name}")
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    if args.spacing_ms < 0:
        fail("--spacing-ms must be non-negative")

    run_known_answer_self_tests()
    model, bus_device, adapter_name = preflight_hardware()

    if args.led == "all":
        requested = list(LED_IDS.items())
    else:
        requested = [(args.led, LED_IDS[args.led])]

    statuses: list[dict[str, object]] = []

    with controller_lock():
        reject_conflicting_driver(bus_device)

        with I2CController(
            bus_device,
            required_read_capabilities(),
        ) as controller:
            for index, (name, led_id) in enumerate(requested):
                try:
                    status = read_led_status(
                        controller,
                        led_id,
                        require_nonzero_checksum=not args.allow_zero_checksum,
                    )
                except (OSError, UgreenError) as exc:
                    if args.led != "all":
                        raise
                    statuses.append(
                        {
                            "led": name,
                            "led_id": led_id,
                            "error": str(exc),
                        }
                    )
                else:
                    statuses.append(status.to_dict())

                if index + 1 < len(requested):
                    time.sleep(args.spacing_ms / 1000)

    output = {
        "project_version": PROJECT_VERSION,
        "model": model,
        "adapter": adapter_name,
        "bus_device": str(bus_device),
        "i2c_address": "0x3a",
        "operation": "read-only status probe",
        "statuses": statuses,
    }

    if args.json:
        print(json.dumps(output, indent=2, sort_keys=True))
    else:
        print(f"Model:   {model}")
        print(f"Adapter: {adapter_name}")
        print(f"Target:  {bus_device} address 0x3a")
        print()
        for item in statuses:
            if "error" in item:
                print(f"{item['led']}: ERROR: {item['error']}")
            else:
                raw = bytes.fromhex(str(item["raw_status_hex"]))
                print_status(
                    parse_status(
                        int(item["led_id"]),
                        raw,
                        require_nonzero_checksum=not args.allow_zero_checksum,
                    )
                )
            print()
        print("No LED setting was changed.")

    return 0


def journal_paths(directory: Path) -> tuple[Path, Path]:
    return (
        directory / "restore-pending.json",
        directory / "last-completed.json",
    )


def _new_roundtrip_journal(
    *,
    model: str,
    bus_device: Path,
    adapter_name: str,
    original: LedStatus,
    requested_rgb: tuple[int, int, int],
) -> dict[str, object]:
    return {
        "schema_version": SCHEMA_VERSION,
        "packet_format_version": PACKET_FORMAT_VERSION,
        "project_version": PROJECT_VERSION,
        "state": "restore_pending",
        "created_at": utc_timestamp(),
        "boot_id": current_boot_id(),
        "model": model,
        "adapter_name": adapter_name,
        "bus_device_at_capture": str(bus_device),
        "i2c_address": "0x3a",
        "operation": "power_rgb_roundtrip",
        "requested_rgb": list(requested_rgb),
        "original": original.to_dict(),
    }


def _mark_journal_complete(
    directory: Path,
    journal: dict[str, object],
    *,
    final_status: LedStatus,
    outcome: str,
    error_message: str | None = None,
) -> None:
    pending, completed = journal_paths(directory)
    final_document = dict(journal)
    final_document.update(
        {
            "state": outcome,
            "completed_at": utc_timestamp(),
            "final": final_status.to_dict(),
        }
    )
    if error_message:
        final_document["error"] = error_message

    write_json_atomically(completed, final_document)

    try:
        pending.unlink()
    except FileNotFoundError:
        pass
    fsync_directory(directory)


def _update_pending_error(
    pending: Path,
    journal: dict[str, object],
    error_message: str,
) -> None:
    updated = dict(journal)
    updated["state"] = "restore_pending"
    updated["last_error_at"] = utc_timestamp()
    updated["last_error"] = error_message
    write_json_atomically(pending, updated)


def _verify_only_rgb_changed(
    original: LedStatus,
    changed: LedStatus,
    requested_rgb: tuple[int, int, int],
) -> None:
    if changed.rgb != requested_rgb:
        fail(
            f"RGB read-back mismatch: requested={requested_rgb}, "
            f"reported={changed.rgb}"
        )

    unchanged = (
        ("mode", original.mode_value, changed.mode_value),
        ("brightness", original.brightness, changed.brightness),
        (
            "total_period_ms",
            original.total_period_ms,
            changed.total_period_ms,
        ),
        ("on_period_ms", original.on_period_ms, changed.on_period_ms),
    )
    differences = [
        f"{name}: {before} -> {after}"
        for name, before, after in unchanged
        if before != after
    ]
    if differences:
        fail(
            "RGB write unexpectedly changed other status fields: "
            + "; ".join(differences)
        )


def _restore_power_rgb_once(
    controller: I2CController,
    original: LedStatus,
    spacing_seconds: float,
) -> LedStatus:
    send_rgb(controller, LED_IDS["power"], original.rgb)
    time.sleep(spacing_seconds)

    result = controller.read_byte_data(LAST_RESULT_REGISTER)
    if result != 1:
        fail(f"Controller rejected or did not confirm restore: 0x80={result}")

    time.sleep(spacing_seconds)
    restored = read_led_status(controller, LED_IDS["power"])

    if restored.raw != original.raw:
        fail(
            "Power LED restore did not return to byte-exact original status. "
            f"original={original.raw.hex()}, restored={restored.raw.hex()}"
        )

    return restored


def cmd_roundtrip_rgb(args: argparse.Namespace) -> int:
    if args.spacing_ms < 0:
        fail("--spacing-ms must be non-negative")
    if args.observe_seconds < 0:
        fail("--observe-seconds must be non-negative")

    validate_write_acknowledgement(args.execute, args.acknowledge)
    run_known_answer_self_tests()

    journal_dir = _safe_state_directory(args.journal_dir)
    pending_path, _completed_path = journal_paths(journal_dir)

    if pending_path.exists():
        fail(
            f"A pending recovery journal already exists: {pending_path}. "
            "Run journal-show or recover-power-rgb before another write test."
        )

    model, bus_device, adapter_name = preflight_hardware()
    spacing_seconds = args.spacing_ms / 1000

    with controller_lock():
        reject_conflicting_driver(bus_device)

        with I2CController(
            bus_device,
            required_write_capabilities(),
        ) as controller:
            original = read_led_status(controller, LED_IDS["power"])
            if original.rgb == args.rgb:
                fail(
                    "Requested temporary RGB matches the current power LED RGB; "
                    "choose a different test color."
                )

            journal = _new_roundtrip_journal(
                model=model,
                bus_device=bus_device,
                adapter_name=adapter_name,
                original=original,
                requested_rgb=args.rgb,
            )
            write_json_atomically(pending_path, journal)

            write_attempted = False
            restored: LedStatus | None = None
            test_error: BaseException | None = None

            try:
                write_attempted = True
                payload = send_rgb(
                    controller,
                    LED_IDS["power"],
                    args.rgb,
                )
                print(f"Write payload: {payload.hex(' ')}")

                time.sleep(spacing_seconds)
                result = controller.read_byte_data(LAST_RESULT_REGISTER)
                if result != 1:
                    fail(
                        "Controller did not confirm temporary RGB write: "
                        f"0x80={result}"
                    )

                time.sleep(spacing_seconds)
                changed = read_led_status(controller, LED_IDS["power"])
                _verify_only_rgb_changed(original, changed, args.rgb)

                print("Temporary power LED RGB verified:")
                print_status(changed)

                if args.observe_seconds > 0:
                    time.sleep(args.observe_seconds)

            except BaseException as exc:
                test_error = exc

            finally:
                if write_attempted:
                    try:
                        restored = _restore_power_rgb_once(
                            controller,
                            original,
                            spacing_seconds,
                        )
                    except BaseException as restore_exc:
                        message = (
                            f"Test error: {test_error!s}; "
                            f"restore error: {restore_exc!s}"
                            if test_error
                            else f"Restore error: {restore_exc!s}"
                        )
                        _update_pending_error(
                            pending_path,
                            journal,
                            message,
                        )
                        raise UgreenError(
                            "Power RGB restoration failed. The pending journal "
                            f"was retained at {pending_path}. {message}"
                        ) from restore_exc

            if restored is None:
                fail("Internal error: no restored status was captured")

            if test_error is not None:
                _mark_journal_complete(
                    journal_dir,
                    journal,
                    final_status=restored,
                    outcome="restored_after_test_failure",
                    error_message=(
                        "KeyboardInterrupt"
                        if isinstance(test_error, KeyboardInterrupt)
                        else str(test_error)
                    ),
                )
                if isinstance(test_error, KeyboardInterrupt):
                    # Cleanup succeeded; preserve interrupt semantics so
                    # main() exits with status 130.
                    print(
                        "Interrupted; original power LED state was restored.",
                        file=sys.stderr,
                    )
                    raise test_error
                raise UgreenError(
                    "The temporary write test failed, but the original power "
                    f"LED state was restored successfully: {test_error}"
                ) from test_error

            _mark_journal_complete(
                journal_dir,
                journal,
                final_status=restored,
                outcome="roundtrip_completed",
            )

            print()
            print("SUCCESS:")
            print("  temporary RGB write accepted")
            print("  0x80 result confirmed")
            print("  status read-back matched requested RGB")
            print("  original power LED state restored byte-for-byte")
            print(f"  audit journal: {journal_dir / 'last-completed.json'}")

    return 0


def _journal_original_power(document: dict[str, object]) -> LedStatus:
    try:
        original = document["original"]
        if not isinstance(original, dict):
            raise TypeError
        raw_hex = original["raw_status_hex"]
        if not isinstance(raw_hex, str):
            raise TypeError
        raw = bytes.fromhex(raw_hex)
    except (KeyError, TypeError, ValueError) as exc:
        fail(f"Pending journal has an invalid original status: {exc}")

    return parse_status(LED_IDS["power"], raw)


def _validate_recovery_journal(document: dict[str, object]) -> None:
    expected = {
        "schema_version": SCHEMA_VERSION,
        "packet_format_version": PACKET_FORMAT_VERSION,
        "model": EXPECTED_MODEL,
        "i2c_address": "0x3a",
        "operation": "power_rgb_roundtrip",
        "state": "restore_pending",
    }
    for key, value in expected.items():
        if document.get(key) != value:
            fail(
                f"Journal validation failed for {key}: "
                f"expected {value!r}, found {document.get(key)!r}"
            )

    saved_boot_id = document.get("boot_id")
    active_boot_id = current_boot_id()
    if saved_boot_id != active_boot_id:
        fail(
            "Pending journal belongs to a different boot. Automatic replay is "
            "refused. Inspect it manually and run a fresh probe instead."
        )


def cmd_recover_power_rgb(args: argparse.Namespace) -> int:
    if args.spacing_ms < 0:
        fail("--spacing-ms must be non-negative")

    validate_write_acknowledgement(args.execute, args.acknowledge)
    run_known_answer_self_tests()

    journal_dir = _safe_state_directory(args.journal_dir)
    pending_path, _completed = journal_paths(journal_dir)
    journal = read_journal(pending_path)
    _validate_recovery_journal(journal)
    original = _journal_original_power(journal)

    model, bus_device, adapter_name = preflight_hardware()
    if journal.get("model") != model:
        fail("Journal model does not match the current system")

    spacing_seconds = args.spacing_ms / 1000

    with controller_lock():
        reject_conflicting_driver(bus_device)

        with I2CController(
            bus_device,
            required_write_capabilities(),
        ) as controller:
            current = read_led_status(controller, LED_IDS["power"])

            if current.raw == original.raw:
                restored = current
                print("Power LED already matches the journaled original state.")
            else:
                restored = _restore_power_rgb_once(
                    controller,
                    original,
                    spacing_seconds,
                )

            _mark_journal_complete(
                journal_dir,
                journal,
                final_status=restored,
                outcome="recovered_same_boot",
            )

    print(f"Recovery complete. Adapter: {adapter_name}")
    return 0


def cmd_journal_show(args: argparse.Namespace) -> int:
    journal_dir = _existing_state_directory(args.journal_dir)
    pending, completed = journal_paths(journal_dir)

    found = False
    for label, path in (("pending", pending), ("last completed", completed)):
        if path.exists():
            found = True
            print(f"=== {label}: {path} ===")
            print(path.read_text(encoding="utf-8"))
    if not found:
        fail(f"No journal files found in {journal_dir}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Safe research utility for the UGREEN DXP2800 LED controller "
            "on TrueNAS SCALE."
        )
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {PROJECT_VERSION}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    self_test = subparsers.add_parser(
        "self-test",
        help="Run offline protocol known-answer tests; no hardware access.",
    )
    self_test.set_defaults(function=cmd_self_test)

    probe = subparsers.add_parser(
        "probe",
        help="Read LED status only; performs no LED state change.",
    )
    probe.add_argument(
        "--led",
        choices=["power", "network", "disk1", "disk2", "all"],
        default="power",
    )
    probe.add_argument("--json", action="store_true")
    probe.add_argument(
        "--allow-zero-checksum",
        action="store_true",
        help=(
            "Accept an otherwise valid all-zero checksum response. "
            "Not recommended for the initial compatibility gate."
        ),
    )
    probe.add_argument(
        "--spacing-ms",
        type=int,
        default=100,
        help="Delay between multiple status reads (default: 100).",
    )
    probe.set_defaults(function=cmd_probe)

    roundtrip = subparsers.add_parser(
        "roundtrip-rgb",
        help=(
            "EXPERIMENTAL: temporarily change only the power LED RGB, "
            "verify it, and restore the byte-exact original status."
        ),
    )
    roundtrip.add_argument("--rgb", required=True, type=parse_rgb)
    roundtrip.add_argument(
        "--journal-dir",
        required=True,
        type=Path,
        help="Root-owned persistent directory beneath /mnt.",
    )
    roundtrip.add_argument(
        "--spacing-ms",
        type=int,
        default=100,
        help="Conservative delay between controller operations (default: 100).",
    )
    roundtrip.add_argument(
        "--observe-seconds",
        type=float,
        default=2.0,
        help="How long to leave the temporary RGB visible (default: 2).",
    )
    roundtrip.add_argument("--execute", action="store_true")
    roundtrip.add_argument(
        "--acknowledge",
        default="",
        metavar="TEXT",
        help=f'Exact required text: "{ACKNOWLEDGEMENT}"',
    )
    roundtrip.set_defaults(function=cmd_roundtrip_rgb)

    recover = subparsers.add_parser(
        "recover-power-rgb",
        help=(
            "Restore the power RGB from a pending same-boot round-trip journal."
        ),
    )
    recover.add_argument(
        "--journal-dir",
        required=True,
        type=Path,
    )
    recover.add_argument(
        "--spacing-ms",
        type=int,
        default=100,
    )
    recover.add_argument("--execute", action="store_true")
    recover.add_argument(
        "--acknowledge",
        default="",
        metavar="TEXT",
        help=f'Exact required text: "{ACKNOWLEDGEMENT}"',
    )
    recover.set_defaults(function=cmd_recover_power_rgb)

    journal = subparsers.add_parser(
        "journal-show",
        help="Display pending and completed journal files.",
    )
    journal.add_argument(
        "--journal-dir",
        required=True,
        type=Path,
    )
    journal.set_defaults(function=cmd_journal_show)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        return int(args.function(args))
    except KeyboardInterrupt:
        print("ERROR: interrupted", file=sys.stderr)
        return 130
    except (UgreenError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

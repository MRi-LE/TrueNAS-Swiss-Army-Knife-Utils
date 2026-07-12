import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import ugreen_leds as leds

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class PacketBuilderTests(unittest.TestCase):
    def test_power_on_known_vector(self):
        command, payload = leds.build_onoff_packet(
            leds.LED_IDS["power"], True
        )
        self.assertEqual(command, 0x00)
        self.assertEqual(
            payload,
            bytes.fromhex(
                "00 a0 01 00 00 03 01 00 00 00 00 a5"
            ),
        )

    def test_power_off_known_vector(self):
        command, payload = leds.build_onoff_packet(
            leds.LED_IDS["power"], False
        )
        self.assertEqual(command, 0x00)
        self.assertEqual(
            payload,
            bytes.fromhex(
                "00 a0 01 00 00 03 00 00 00 00 00 a4"
            ),
        )

    def test_network_id_is_excluded_from_checksum(self):
        command, payload = leds.build_onoff_packet(
            leds.LED_IDS["network"], True
        )
        self.assertEqual(command, 0x01)
        self.assertEqual(
            payload,
            bytes.fromhex(
                "01 a0 01 00 00 03 01 00 00 00 00 a5"
            ),
        )
        self.assertNotEqual(payload[-2:], bytes.fromhex("00 a6"))

    def test_disk1_rgb_multi_parameter_vector(self):
        command, payload = leds.build_rgb_packet(
            leds.LED_IDS["disk1"],
            0x12,
            0x34,
            0x56,
        )
        self.assertEqual(command, 0x02)
        self.assertEqual(
            payload,
            bytes.fromhex(
                "02 a0 01 00 00 02 12 34 56 00 01 3f"
            ),
        )

    def test_blink_encodes_total_then_on_time_big_endian(self):
        command, payload = leds.build_blink_packet(
            leds.LED_IDS["power"],
            on_ms=400,
            off_ms=600,
        )
        self.assertEqual(command, 0x00)
        self.assertEqual(payload[6:10], bytes.fromhex("03 e8 01 90"))

    def test_timing_overflow_is_rejected(self):
        with self.assertRaises(ValueError):
            leds.build_blink_packet(
                leds.LED_IDS["power"],
                on_ms=40_000,
                off_ms=40_000,
            )

    def test_unknown_led_is_rejected(self):
        with self.assertRaises(ValueError):
            leds.build_rgb_packet(9, 1, 2, 3)


class StatusDecoderTests(unittest.TestCase):
    SAMPLE = bytes.fromhex(
        "02 b4 ff 00 ff 03 e8 01 90 04 30"
    )

    def test_documented_sample(self):
        status = leds.parse_status(
            leds.LED_IDS["power"],
            self.SAMPLE,
        )
        self.assertEqual(status.mode, "blink")
        self.assertEqual(status.brightness, 180)
        self.assertEqual(status.rgb, (255, 0, 255))
        self.assertEqual(status.total_period_ms, 1000)
        self.assertEqual(status.on_period_ms, 400)
        self.assertEqual(status.off_period_ms, 600)
        self.assertEqual(status.checksum, 0x0430)

    def test_bad_checksum_is_rejected(self):
        broken = self.SAMPLE[:-1] + b"\x31"
        with self.assertRaises(leds.UgreenError):
            leds.parse_status(
                leds.LED_IDS["power"],
                broken,
            )

    def test_zero_response_is_rejected_by_default(self):
        with self.assertRaises(leds.UgreenError):
            leds.parse_status(
                leds.LED_IDS["power"],
                b"\x00" * 11,
            )

    def test_zero_response_can_be_parsed_explicitly(self):
        status = leds.parse_status(
            leds.LED_IDS["power"],
            b"\x00" * 11,
            require_nonzero_checksum=False,
        )
        self.assertEqual(status.mode, "off")
        self.assertEqual(status.rgb, (0, 0, 0))

    def test_inconsistent_timing_is_reported_not_rejected(self):
        # on-period (500 ms) > total period (100 ms): stale timing bytes in
        # a checksummed response must parse, flagged via timing_consistent.
        body = bytes.fromhex("01 80 00 ff 00 00 64 01 f4")
        checksum = sum(body).to_bytes(2, "big")
        status = leds.parse_status(leds.LED_IDS["power"], body + checksum)
        self.assertEqual(status.mode, "on")
        self.assertEqual(status.on_period_ms, 500)
        self.assertEqual(status.total_period_ms, 100)
        self.assertFalse(status.timing_consistent)
        self.assertFalse(
            status.to_dict()["decoded"]["timing_consistent"]
        )


class RuntimeGateTests(unittest.TestCase):
    def test_runtime_self_test_survives_python_optimization(self):
        """
        The in-process known-answer gate must fail on a broken builder even
        under `python3 -O`, where bare assert statements are stripped.
        """
        program = r"""
import ugreen_leds as leds

original = leds.build_write_packet

def broken_builder(led_id, operation, params):
    command, payload = original(led_id, operation, params)
    modified = bytearray(payload)
    checksum = (int.from_bytes(modified[-2:], "big") + led_id) & 0xFFFF
    modified[-2:] = checksum.to_bytes(2, "big")
    return command, bytes(modified)

leds.build_write_packet = broken_builder

try:
    leds.run_known_answer_self_tests()
except leds.UgreenError:
    raise SystemExit(0)

raise SystemExit(1)
"""
        result = subprocess.run(
            [sys.executable, "-O", "-c", program],
            cwd=PROJECT_ROOT,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            "Known-answer gate passed a broken builder under python3 -O",
        )


class StateDirectoryTests(unittest.TestCase):
    def test_invalid_state_path_creates_nothing(self):
        with tempfile.TemporaryDirectory() as temporary:
            invalid = Path(temporary) / "must-not-exist" / "state"
            with self.assertRaises(leds.UgreenError):
                leds._safe_state_directory(invalid)
            self.assertFalse(invalid.exists())
            self.assertFalse(invalid.parent.exists())

    def test_missing_parent_is_rejected_without_creation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "does-not-exist" / "state"
            with self.assertRaises(leds.UgreenError):
                leds._safe_state_directory(target, root=root)
            self.assertFalse(target.exists())
            self.assertFalse(target.parent.exists())

    def test_symlinked_parent_escaping_root_is_rejected(self):
        with tempfile.TemporaryDirectory() as inside, \
                tempfile.TemporaryDirectory() as outside:
            root = Path(inside)
            escape = root / "escape"
            os.symlink(outside, escape)
            target = escape / "state"
            with self.assertRaises(leds.UgreenError):
                leds._safe_state_directory(target, root=root)
            self.assertFalse((Path(outside) / "state").exists())

    @unittest.skipUnless(os.geteuid() == 0, "ownership checks require root")
    def test_valid_path_creates_only_final_component(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            os.chmod(root, 0o700)
            parent = root / "dataset"
            os.mkdir(parent, mode=0o700)
            target = parent / "state"
            resolved = leds._safe_state_directory(target, root=root)
            self.assertTrue(resolved.is_dir())
            self.assertEqual(resolved.stat().st_mode & 0o777, 0o700)

    @unittest.skipUnless(os.geteuid() == 0, "ownership checks require root")
    def test_existing_directory_must_be_exactly_0700(self):
        # Regression: a pre-existing 0500 directory (root-only, but not
        # 0700) was previously accepted despite documentation claiming
        # exact-0700 enforcement.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            os.chmod(root, 0o700)
            parent = root / "dataset"
            os.mkdir(parent, mode=0o700)
            target = parent / "state"
            os.mkdir(target, mode=0o500)
            with self.assertRaises(leds.UgreenError):
                leds._safe_state_directory(target, root=root)

    @unittest.skipUnless(os.geteuid() == 0, "ownership checks require root")
    def test_creation_mode_survives_restrictive_umask(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            os.chmod(root, 0o700)
            parent = root / "dataset"
            os.mkdir(parent, mode=0o700)
            target = parent / "state"
            previous_umask = os.umask(0o277)
            try:
                resolved = leds._safe_state_directory(target, root=root)
            finally:
                os.umask(previous_umask)
            self.assertEqual(resolved.stat().st_mode & 0o777, 0o700)


    @unittest.skipUnless(os.geteuid() == 0, "ownership checks require root")
    def test_failed_normalization_removes_created_directory(self):
        # Regression: if mkdir succeeds but permission normalization fails
        # (e.g. chmod rejected by a Restricted NFSv4 ACL mode on TrueNAS),
        # the newly created directory must not remain behind.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            os.chmod(root, 0o700)
            parent = root / "dataset"
            os.mkdir(parent, mode=0o700)
            target = parent / "state"

            original_fchmod = os.fchmod

            def failing_fchmod(fd, mode):
                raise PermissionError("simulated ACL chmod rejection")

            os.fchmod = failing_fchmod
            try:
                with self.assertRaises(leds.UgreenError):
                    leds._safe_state_directory(target, root=root)
            finally:
                os.fchmod = original_fchmod

            self.assertFalse(target.exists())


class AtomicWriterTests(unittest.TestCase):
    def test_missing_parent_is_refused_without_temp_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing_parent = Path(temporary) / "absent"
            target = missing_parent / "restore-pending.json"
            with self.assertRaises(leds.UgreenError):
                leds.write_json_atomically(target, {"k": "v"})
            self.assertFalse(missing_parent.exists())
            leftovers = list(Path(temporary).iterdir())
            self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()

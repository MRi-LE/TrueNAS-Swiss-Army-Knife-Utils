import unittest

import ugreen_leds as leds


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


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import unittest

from adcom_archive.segments import SegmentParts, parse_segment
from adcom_archive.timestamps import format_timestamp, parse_timestamp


class TimestampTests(unittest.TestCase):
    def test_normalizes_to_utc_with_normal_microseconds(self) -> None:
        self.assertEqual(
            format_timestamp(parse_timestamp("2026-08-13T10:00:00.1234567-06:00")),
            "2026-08-13T16:00:00.123456Z",
        )
        self.assertEqual(
            format_timestamp(parse_timestamp("2026-08-13T16:00:00Z")),
            "2026-08-13T16:00:00.000000Z",
        )

    def test_rejects_naive_and_invalid_timestamps(self) -> None:
        for value in ("2026-08-13T16:00:00", "not-a-time"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_timestamp(value)

    def test_canonical_text_order_matches_time_order(self) -> None:
        values = [
            format_timestamp(parse_timestamp("2026-01-01T00:00:01Z")),
            format_timestamp(parse_timestamp("2025-12-31T18:00:00-06:00")),
            format_timestamp(parse_timestamp("2026-01-01T00:00:00.5Z")),
        ]
        self.assertEqual(values[1], "2026-01-01T00:00:00.000000Z")
        self.assertEqual(sorted(values), [values[1], values[2], values[0]])


class SegmentTests(unittest.TestCase):
    def test_expected_segment_shapes(self) -> None:
        cases = (
            (
                "defenseSPEND_100_TO_500:20",
                "defense",
                SegmentParts("defenseSPEND_100_TO_500:20", "SPEND_100_TO_500", 20),
            ),
            ("crusade:0", "crusade", SegmentParts("crusade:0", None, 0)),
            ("other:12", "crusade", SegmentParts("other:12", None, 12)),
            ("crusade:any", "crusade", SegmentParts("crusade:any", None, None)),
            ("crusade", "crusade", SegmentParts("crusade", None, None)),
            ("NO DIVISION", "crusade", SegmentParts(None, None, None)),
            ("NONE", "crusade", SegmentParts(None, None, None)),
            (None, "crusade", SegmentParts(None, None, None)),
        )
        for raw, name, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(parse_segment(raw, name), expected)


if __name__ == "__main__":
    unittest.main()

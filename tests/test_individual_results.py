from __future__ import annotations

import json
import unittest
from pathlib import Path

from adcom_archive.parsers.individual_results import (
    IndividualResultError,
    is_not_found_response,
    parse_individual_result,
)


LTE_GUID = "TEST-LTE"
PLAYER_ID = "PLAYER"
FIXTURES = Path(__file__).parent / "fixtures"


def found_payload(
    *,
    player_id: str = PLAYER_ID,
    segment_score: float | None = None,
    resolved: object = ...,
) -> dict[str, object]:
    payload = json.loads(
        (FIXTURES / "missing_archive_found.json").read_text(encoding="utf-8")
    )
    result_map = payload["resultMap"]
    archived = result_map["results"]["rootResults"]["offsetResults"][
        "archivedEntry"
    ]
    segment_archived = result_map["segmentResults"]["offsetResults"][
        "archivedEntry"
    ]
    archived["playerId"] = player_id
    segment_archived["playerId"] = player_id
    if segment_score is not None:
        segment_archived["score"] = segment_score
    if resolved is ...:
        result_map["resolvedPlayers"]["objectArray"][0]["playerId"] = player_id
    else:
        result_map["resolvedPlayers"] = resolved
    return payload


class IndividualResultParserTests(unittest.TestCase):
    def test_real_shape_maps_result_and_ignores_current_custom_data(self) -> None:
        result = parse_individual_result(
            found_payload(),
            lte_guid=LTE_GUID,
            lte_name="Fixture LTE",
            player_id=PLAYER_ID,
            observed_at="2026-08-30T00:00:00.000000Z",
        )
        self.assertEqual((result.position, result.player_count), (2, 20))
        self.assertEqual((result.score, result.ranked_score), (100.0, 101.5))
        self.assertEqual(result.segment.segment_id, "Fixture LTESILVER:4")
        self.assertEqual(result.segment.category, "SILVER")
        self.assertEqual(result.segment.number, 4)
        self.assertEqual(result.segment_position_reported, 1)
        self.assertEqual(result.playermeta_sequence, 9)
        self.assertEqual(
            result.playermeta_audit_updated, "2024-01-02T00:00:00.000000Z"
        )

    def test_sandbox_root_is_valid_but_distinct_from_global(self) -> None:
        payload = found_payload()
        payload["resultMap"]["results"]["rootResults"]["offsetResults"][
            "archivedEntry"
        ]["root"] = "sandbox"
        payload["resultMap"]["segmentResults"] = None
        result = parse_individual_result(
            payload,
            lte_guid=LTE_GUID,
            lte_name="Fixture LTE",
            player_id=PLAYER_ID,
            observed_at="observed",
        )
        self.assertEqual(result.root, "sandbox")

        payload["resultMap"]["results"]["rootResults"]["offsetResults"][
            "archivedEntry"
        ]["root"] = "unknown"
        with self.assertRaisesRegex(IndividualResultError, "global or sandbox"):
            parse_individual_result(
                payload,
                lte_guid=LTE_GUID,
                lte_name="Fixture LTE",
                player_id=PLAYER_ID,
                observed_at="observed",
            )

    def test_resolved_player_is_optional_but_duplicate_or_mismatch_is_not(self) -> None:
        sparse = parse_individual_result(
            found_payload(resolved=None),
            lte_guid=LTE_GUID,
            lte_name="Fixture LTE",
            player_id=PLAYER_ID,
            observed_at="observed",
        )
        self.assertIsNone(sparse.playermeta_sequence)

        mismatch = found_payload(
            resolved={
                "objectArray": [{"playerId": "OTHER", "project": "adcom"}],
                "available": 1,
                "offset": 0,
                "count": 1,
            }
        )
        with self.assertRaisesRegex(IndividualResultError, "does not match"):
            parse_individual_result(
                mismatch,
                lte_guid=LTE_GUID,
                lte_name="Fixture LTE",
                player_id=PLAYER_ID,
                observed_at="observed",
            )

    def test_sparse_resolved_player_maps_null_metadata(self) -> None:
        payload = found_payload(
            resolved={
                "objectArray": [
                    {
                        "playerId": PLAYER_ID,
                        "guid": None,
                        "project": None,
                        "identifiers": None,
                        "images": None,
                        "customData": None,
                        "audit": None,
                        "sequence": 0,
                    }
                ],
                "available": 1,
                "offset": 0,
                "count": 1,
            }
        )
        result = parse_individual_result(
            payload,
            lte_guid=LTE_GUID,
            lte_name="Fixture LTE",
            player_id=PLAYER_ID,
            observed_at="observed",
        )
        self.assertIsNone(result.playermeta_sequence)
        self.assertIsNone(result.playermeta_audit_created)
        self.assertIsNone(result.playermeta_audit_updated)

        payload["resultMap"]["resolvedPlayers"]["objectArray"][0][
            "project"
        ] = "other"
        with self.assertRaisesRegex(IndividualResultError, "project"):
            parse_individual_result(
                payload,
                lte_guid=LTE_GUID,
                lte_name="Fixture LTE",
                player_id=PLAYER_ID,
                observed_at="observed",
            )

    def test_conflicting_repeated_entry_and_null_result_map_fail(self) -> None:
        with self.assertRaisesRegex(IndividualResultError, "disagree"):
            parse_individual_result(
                found_payload(segment_score=99),
                lte_guid=LTE_GUID,
                lte_name="Fixture LTE",
                player_id=PLAYER_ID,
                observed_at="observed",
            )
        payload = found_payload()
        payload["resultMap"] = None
        with self.assertRaisesRegex(IndividualResultError, "resultMap"):
            parse_individual_result(
                payload,
                lte_guid=LTE_GUID,
                lte_name="Fixture LTE",
                player_id=PLAYER_ID,
                observed_at="observed",
            )

    def test_only_exact_404_shape_is_not_found(self) -> None:
        payload = json.loads(
            (FIXTURES / "missing_archive_not_found.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertTrue(is_not_found_response(payload))
        self.assertFalse(is_not_found_response({**payload, "error": "other"}))
        self.assertFalse(is_not_found_response({**payload, "resultMap": {}}))


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import copy
import gzip
import json
import tempfile
import unittest
from pathlib import Path

from adcom_archive.parsers.full_json import FullJsonError, parse_full_json


LTE_GUID = "TEST-LTE-JSON"
OBSERVED_AT = "2026-08-13T16:00:00.123456Z"


def valid_payload() -> dict:
    return {
        "project": "adcom",
        "status": "ok",
        "error": None,
        "resultMap": {
            "results": {
                "rootResults": {
                    "topResults": {
                        "rankedEntry": [
                            {
                                "leaderboardGuid": LTE_GUID,
                                "playerId": "PLAYER-A",
                                "position": {"position": 0, "count": 3},
                                "score": 100,
                                "rankedScore": 100.75,
                            },
                            {
                                "leaderboardGuid": LTE_GUID,
                                "playerId": "PLAYER-B",
                                "position": {"position": 1, "count": 3},
                                "score": 95,
                                "rankedScore": 95.5,
                            },
                            {
                                "leaderboardGuid": LTE_GUID,
                                "playerId": "PLAYER-C",
                                "position": {"position": 2, "count": 3},
                                "score": 95,
                                "rankedScore": 95.5,
                            },
                        ]
                    }
                }
            },
            "resolvedPlayers": {
                "objectArray": [
                    {
                        "playerId": "PLAYER-B",
                        "sequence": 0,
                        "audit": {"created": None, "updated": None},
                        "customData": {"avatarId": None, "lteRank": None},
                    },
                    {
                        "playerId": "PLAYER-A",
                        "sequence": 12,
                        "audit": {
                            "created": "2026-08-13T09:00:00.1234567-06:00",
                            "updated": "2026-08-13T15:01:02Z",
                        },
                        "customData": {"avatarId": "avatar-test", "lteRank": 4},
                    },
                ]
            },
        },
    }


def write_payload(path: Path, payload: dict) -> None:
    if path.name.endswith(".json.gz"):
        with gzip.open(path, "wt", encoding="utf-8") as output:
            json.dump(payload, output)
    else:
        path.write_text(json.dumps(payload), encoding="utf-8")


class FullJsonParserTests(unittest.TestCase):
    def test_plain_and_gzip_parse_identically_with_left_join_and_ties(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            plain = root / f"{LTE_GUID}.json"
            compressed = root / f"{LTE_GUID}.json.gz"
            payload = valid_payload()
            write_payload(plain, payload)
            write_payload(compressed, payload)

            plain_result = parse_full_json(
                plain,
                lte_guid=LTE_GUID,
                player_observed_at=OBSERVED_AT,
                accept_custom_data=True,
            )
            gzip_result = parse_full_json(
                compressed,
                lte_guid=LTE_GUID,
                player_observed_at=OBSERVED_AT,
                accept_custom_data=True,
            )

        self.assertEqual(plain_result, gzip_result)
        self.assertEqual(plain_result.player_count, 3)
        self.assertEqual(plain_result.resolved_player_count, 2)
        self.assertEqual(plain_result.missing_resolved_player_count, 1)
        player_a, player_b, player_c = plain_result.players
        self.assertEqual(player_a.playermeta_sequence, 12)
        self.assertEqual(
            player_a.playermeta_audit_created,
            "2026-08-13T15:00:00.123456Z",
        )
        self.assertEqual(player_a.custom_avatar_id, "avatar-test")
        self.assertEqual(player_a.custom_lte_rank, 4)
        self.assertIsNone(player_b.playermeta_sequence)
        self.assertIsNone(player_c.playermeta_sequence)
        self.assertEqual(player_c.custom_data_accepted, 1)

    def test_sparse_metadata_is_null_and_delayed_custom_data_is_not_validated(self) -> None:
        payload = valid_payload()
        resolved = payload["resultMap"]["resolvedPlayers"]["objectArray"]
        resolved[0] = {"playerId": "PLAYER-B", "customData": ["malformed"]}
        resolved[1]["customData"] = {"avatarId": 999, "lteRank": "wrong"}
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / f"{LTE_GUID}.json"
            write_payload(path, payload)
            result = parse_full_json(
                path,
                lte_guid=LTE_GUID,
                player_observed_at=OBSERVED_AT,
                accept_custom_data=False,
            )
        for player in result.players:
            self.assertEqual(player.custom_data_accepted, 0)
            self.assertIsNone(player.custom_avatar_id)
            self.assertIsNone(player.custom_lte_rank)
        self.assertIsNone(result.players[1].playermeta_sequence)
        self.assertIsNone(result.players[1].playermeta_audit_created)

    def test_on_time_custom_data_wrong_types_fail(self) -> None:
        cases = (
            ["not-an-object"],
            {"avatarId": 1, "lteRank": 2},
            {"avatarId": "valid", "lteRank": True},
            {"avatarId": "valid", "lteRank": "2"},
        )
        for custom_data in cases:
            with self.subTest(custom_data=custom_data):
                payload = valid_payload()
                payload["resultMap"]["resolvedPlayers"]["objectArray"][0][
                    "customData"
                ] = custom_data
                with tempfile.TemporaryDirectory() as temporary_directory:
                    path = Path(temporary_directory) / f"{LTE_GUID}.json"
                    write_payload(path, payload)
                    with self.assertRaises(FullJsonError):
                        parse_full_json(
                            path,
                            lte_guid=LTE_GUID,
                            player_observed_at=OBSERVED_AT,
                            accept_custom_data=True,
                        )

    def test_corrupt_containers_and_required_response_shape_fail(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            corrupt_gzip = root / f"{LTE_GUID}.json.gz"
            corrupt_gzip.write_bytes(b"not gzip")
            invalid_utf8 = root / f"{LTE_GUID}.json"
            invalid_utf8.write_bytes(b"\xff")
            for path in (corrupt_gzip, invalid_utf8):
                with self.subTest(path=path), self.assertRaises(FullJsonError):
                    parse_full_json(
                        path,
                        lte_guid=LTE_GUID,
                        player_observed_at=OBSERVED_AT,
                        accept_custom_data=False,
                    )

            for field in ("project", "status", "error", "resultMap"):
                malformed = valid_payload()
                del malformed[field]
                path = root / f"missing-{field}.json"
                write_payload(path, malformed)
                with self.subTest(field=field), self.assertRaises(FullJsonError):
                    parse_full_json(
                        path,
                        lte_guid=LTE_GUID,
                        player_observed_at=OBSERVED_AT,
                        accept_custom_data=False,
                    )

    def test_incoherent_ranked_and_resolved_populations_fail(self) -> None:
        cases: list[tuple[str, callable]] = [
            (
                "wrong leaderboard",
                lambda payload: payload["resultMap"]["results"]["rootResults"][
                    "topResults"
                ]["rankedEntry"][0].update(leaderboardGuid="OTHER"),
            ),
            (
                "duplicate player",
                lambda payload: payload["resultMap"]["results"]["rootResults"][
                    "topResults"
                ]["rankedEntry"][1].update(playerId="PLAYER-A"),
            ),
            (
                "boolean position",
                lambda payload: payload["resultMap"]["results"]["rootResults"][
                    "topResults"
                ]["rankedEntry"][0]["position"].update(position=True),
            ),
            (
                "inconsistent count",
                lambda payload: payload["resultMap"]["results"]["rootResults"][
                    "topResults"
                ]["rankedEntry"][0]["position"].update(count=4),
            ),
            (
                "wrong ordering",
                lambda payload: payload["resultMap"]["results"]["rootResults"][
                    "topResults"
                ]["rankedEntry"][1].update(rankedScore=101),
            ),
            (
                "extra resolved",
                lambda payload: payload["resultMap"]["resolvedPlayers"][
                    "objectArray"
                ].append({"playerId": "NOT-RANKED"}),
            ),
            (
                "duplicate resolved",
                lambda payload: payload["resultMap"]["resolvedPlayers"][
                    "objectArray"
                ].append(copy.deepcopy(payload["resultMap"]["resolvedPlayers"]["objectArray"][0])),
            ),
            (
                "nonfinite score",
                lambda payload: payload["resultMap"]["results"]["rootResults"][
                    "topResults"
                ]["rankedEntry"][0].update(score=float("nan")),
            ),
        ]
        for name, mutate in cases:
            with self.subTest(name=name):
                payload = valid_payload()
                mutate(payload)
                with tempfile.TemporaryDirectory() as temporary_directory:
                    path = Path(temporary_directory) / f"{LTE_GUID}.json"
                    write_payload(path, payload)
                    with self.assertRaises(FullJsonError):
                        parse_full_json(
                            path,
                            lte_guid=LTE_GUID,
                            player_observed_at=OBSERVED_AT,
                            accept_custom_data=False,
                        )


if __name__ == "__main__":
    unittest.main()

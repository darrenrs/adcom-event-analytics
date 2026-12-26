from __future__ import annotations

import copy
import io
import importlib.util
import sqlite3
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from adcom_archive import balance_catalog, trophy_simulation


SCRIPT = Path(__file__).parent.parent / "tools" / "trophy_maximums.py"
SPEC = importlib.util.spec_from_file_location("trophy_maximums", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
trophy_maximums = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = trophy_maximums
SPEC.loader.exec_module(trophy_maximums)


BalanceSimulator = trophy_simulation.BalanceSimulator
ScheduledLte = trophy_simulation.ScheduledLte
expand_schedule = trophy_maximums.expand_schedule
load_database_events = trophy_maximums.load_database_events
load_version_catalogs = balance_catalog.load_version_catalogs
write_tsv = trophy_maximums.write_tsv


def small_balance() -> dict:
    return {
        "Ads": [
            {
                "Name": "Propaganda Boost",
                "Rewards": [{"RewardId": "PROP"}],
            }
        ],
        "Experiments": [
            {"Id": "PROP", "Rewards": [{"Value": 2}]},
            {
                "Id": "DAY_WARP",
                "Rewards": [{"Type": "ResourceSurge", "Value": 86_400}],
            },
        ],
        "Ranks": [
            {"Rank": "1", "Missions": "0", "ActiveMissionCount": 3, "GachaMultiplierTrophy": 1},
            {"Rank": "2", "Missions": "1", "ActiveMissionCount": 3, "GachaMultiplierTrophy": 2},
        ],
        "Missions": [
            {
                "Id": "M1",
                "Condition": {"ConditionType": "ResourceQuantity", "ConditionId": "last", "Threshold": 1},
                "Reward": {"RewardId": "armored", "Value": 1},
            },
            {
                "Id": "M2",
                "Condition": {"ConditionType": "ResourceQuantity", "ConditionId": "last", "Threshold": 1},
                "Reward": {"RewardId": "plastic", "Value": 1},
            },
            {
                "Id": "M3",
                "Condition": {"ConditionType": "ResearchersUpgradedSinceSubscription", "ConditionId": "any", "Threshold": 2},
                "Reward": {"RewardId": "sc_m01", "Value": 1},
            },
            {
                "Id": "M4",
                "Condition": {"ConditionType": "ResourcesEarnedSinceSubscription", "ConditionId": "resource", "Threshold": 1},
                "Reward": {"RewardId": "armored", "Value": 1},
            },
            {
                "Id": "M5",
                "Condition": {"ConditionType": "ResearchersUpgradedSinceSubscription", "ConditionId": "any", "Threshold": 2},
                "Reward": {"RewardId": "plastic", "Value": 1},
            },
        ],
        "GachaScripts": [
            {"GachaId": "sc_m01", "Trophy": 7},
            {"GachaId": "first", "Trophy": 11},
        ],
        "GachaLootTable": [
            {"Id": "plastic", "TrophyMin": 10, "TrophyMax": 10},
            {"Id": "armored", "TrophyMin": 50, "TrophyMax": 50},
        ],
        "GachaFreeCycle": [{"ScriptId": "first", "Cycle": ["plastic", "armored"]}],
        "FreeGachaData": {"TimeBetweenGachas": 10, "MaxStackCount": 2},
        "ResearcherRankCosts": [
            {"Rarity": "LteCommon", "Quantity": [1]},
            {"Rarity": "LteRare", "Quantity": [1]},
        ],
        "Researchers": [
            {
                "Id": "speed",
                "Rarity": "LteCommon",
                "ModType": "GenManagerAndSpeedMult",
                "TargetIds": ["last"],
                "ExpoMultiplier": 1,
                "ExpoGrowth": 1,
                "BasePower": 0,
                "CurveModifier": 0,
                "UpgradePower": 0,
            },
            {
                "Id": "trade",
                "Rarity": "LteRare",
                "ModType": "TradePayoutMultiplier",
                "TargetIds": ["resource"],
                "ExpoMultiplier": 1,
                "ExpoGrowth": 1,
                "BasePower": 0,
                "CurveModifier": 0,
                "UpgradePower": 0,
            },
        ],
        "Industries": [{"Id": "industry"}],
        "Resources": [{"Id": "resource"}],
        "Generators": [
            {
                "Id": "comradegenerator",
                "Generate": {"Resource": "comrade", "Qty": 1},
                "BaseCompletionTime": 1,
                "Crit": {"ChancePercent": 0, "Multiplier": 1},
            },
            {
                "Id": "last",
                "IndustryId": "industry",
                "Generate": {"Resource": "resource", "Qty": 1},
                "BaseCompletionTime": 1,
                "Crit": {"ChancePercent": 0, "Multiplier": 1},
                "Cost": [{"Resource": "Comrade", "Qty": 1}],
            },
        ],
        "Trades": [
            {
                "Resource": "resource",
                "CostExponent": 10,
                "CostMultiplier": 500,
                "ComradeAdd": 1,
                "MaxLevel": 2,
            }
        ],
    }


class TrophyMaximumTests(unittest.TestCase):
    def test_database_events_join_exact_tracker_balance_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "archive.sqlite3"
            connection = sqlite3.connect(database)
            connection.execute(
                """
                CREATE TABLE lte (
                    lteGuid TEXT NOT NULL,
                    lteName TEXT NOT NULL,
                    lteDateFrom TEXT NOT NULL,
                    lteDateTo TEXT NOT NULL
                )
                """
            )
            connection.execute(
                "INSERT INTO lte VALUES (?, ?, ?, ?)",
                (
                    "guid-1",
                    "stone",
                    "2026-01-01T16:00:00.000000Z",
                    "2026-01-05T15:59:00.000000Z",
                ),
            )
            connection.commit()
            connection.close()

            events = load_database_events(
                database,
                (
                    balance_catalog.VersionBalanceCatalog(
                        "6.53",
                        datetime(2025, 12, 2, tzinfo=UTC),
                        {"stone": ("stone-bal-4", Path("stone.json"))},
                    ),
                ),
            )
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].lte_guid, "guid-1")
            self.assertEqual(events[0].lte_name, "stone")
            self.assertEqual(events[0].balance_id, "stone-bal-4")
            self.assertEqual(events[0].balance_version, "6.53")
            self.assertEqual(events[0].duration_seconds, 345_540)

    def test_database_event_without_tracker_balance_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "archive.sqlite3"
            connection = sqlite3.connect(database)
            connection.execute(
                """
                CREATE TABLE lte (
                    lteGuid TEXT NOT NULL,
                    lteName TEXT NOT NULL,
                    lteDateFrom TEXT NOT NULL,
                    lteDateTo TEXT NOT NULL
                )
                """
            )
            connection.execute(
                "INSERT INTO lte VALUES ('guid-1', 'unknown', '2026-01-01Z', '2026-01-02Z')"
            )
            connection.commit()
            connection.close()

            with self.assertRaisesRegex(
                trophy_simulation.TrophySimulationError,
                "unknown",
            ):
                load_database_events(
                    database,
                    (
                        balance_catalog.VersionBalanceCatalog(
                            "6.53",
                            datetime(2025, 12, 2, tzinfo=UTC),
                            {"stone": ("stone-bal-4", Path("stone.json"))},
                        ),
                    ),
                )

    def test_version_catalog_supports_old_and_new_manifest_shapes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            release_dates = root / "release_dates.json"
            release_dates.write_text(
                '{"6.37":"2024-08-20","6.52":"2025-12-02"}',
                encoding="utf-8",
            )
            old_dir = root / "6.37"
            new_dir = root / "6.52"
            (old_dir / "data").mkdir(parents=True)
            (new_dir / "data").mkdir(parents=True)
            (old_dir / "manifest.json").write_text(
                '{"Balance":{"stone-bal-3":"https://example/Balance.old.json.gz"}}',
                encoding="utf-8",
            )
            (new_dir / "manifest.json").write_text(
                '{"VersionSettings":{"Balance":{"Urls":'
                '{"stone-bal-4":"CombinedBalance.new.json.gz"}}}}',
                encoding="utf-8",
            )
            (old_dir / "data" / "Balance.old.json").write_text("{}", encoding="utf-8")
            (new_dir / "data" / "CombinedBalance.new.json").write_text(
                "{}", encoding="utf-8"
            )

            catalogs = load_version_catalogs(root, release_dates)
            self.assertEqual([catalog.version for catalog in catalogs], ["6.37", "6.52"])
            self.assertEqual(catalogs[0].paths_by_name["stone"][0], "stone-bal-3")
            self.assertEqual(
                catalogs[1].paths_by_name["stone"][1].name,
                "CombinedBalance.new.json",
            )

    def test_version_catalog_supports_legacy_data_config_and_raw_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            current = root / "current"
            legacy = root / "legacy"
            current.mkdir()
            release_dates = root / "release_dates.json"
            release_dates.write_text('{"6.29":"2023-10-04"}', encoding="utf-8")
            version_dir = legacy / "6.29"
            (version_dir / "raw").mkdir(parents=True)
            (version_dir / "_DataConfig.json").write_text(
                '{"Balance":{"stone-bal-4":'
                '"https://example/Balance.legacy.json.gz"}}',
                encoding="utf-8",
            )
            (version_dir / "raw" / "Balance.legacy.json").write_text(
                "{}", encoding="utf-8"
            )

            catalogs = load_version_catalogs(
                current,
                release_dates,
                legacy_data_files_dir=legacy,
            )
            self.assertEqual(catalogs[0].version, "6.29")
            self.assertEqual(
                catalogs[0].paths_by_name["stone"][1],
                version_dir / "raw" / "Balance.legacy.json",
            )

    def test_premax_priority_and_postmax_daily_progression(self) -> None:
        simulator = BalanceSimulator("test-bal", small_balance())
        # Rank 1 requires one completion. The other two visible missions are
        # choices, not extra rank requirements, so the scripted mission is the
        # only one claimed before max rank.
        self.assertEqual(simulator.premax_trophies, Decimal(7))
        results = simulator.simulate_checkpoints((0, 1))
        self.assertEqual(results[0], 7)
        # Both deferred ownership missions, an earned-since-activation mission,
        # and an automatic upgrade mission open at the 2x max-rank coefficient.
        self.assertEqual(results[1], 247)

    def test_postmax_dark_science_earned_mission_is_capsule_supported(self) -> None:
        balance = small_balance()
        balance["Missions"][3]["Condition"] = {
            "ConditionType": "ResourcesEarnedSinceSubscription",
            "ConditionId": "darkscience",
            "Threshold": 2_000,
        }
        simulator = BalanceSimulator("test-bal", balance)
        state = simulator._fresh_state()
        dark_science = next(
            active
            for active in state.active
            if simulator.missions[active.index]["Id"] == "M4"
        )
        self.assertTrue(simulator._mission_is_complete(state, dark_science))

    def test_comrades_prioritize_future_bottom_mission_then_split_even_budgets(self) -> None:
        balance = small_balance()
        balance["Missions"][0]["Condition"]["Threshold"] = 10_000_000_020
        balance["Missions"][0]["Condition"]["ConditionId"] = "last2"
        balance["Industries"].append({"Id": "industry2"})
        balance["Resources"].append({"Id": "resource2"})
        balance["Generators"].append(
            {
                "Id": "last2",
                "IndustryId": "industry2",
                "Generate": {"Resource": "resource2", "Qty": 1},
                "BaseCompletionTime": 1,
                "Crit": {"ChancePercent": 0, "Multiplier": 1},
                "Cost": [{"Resource": "Comrade", "Qty": 3}],
            }
        )
        second_speed = copy.deepcopy(balance["Researchers"][0])
        second_speed["Id"] = "speed2"
        second_speed["TargetIds"] = ["last2"]
        balance["Researchers"].append(second_speed)
        second_trade = copy.deepcopy(balance["Trades"][0])
        second_trade["Resource"] = "resource2"
        balance["Trades"].append(second_trade)

        simulator = BalanceSimulator("test-bal", balance)
        state = simulator._fresh_state()
        state.comrades = 60
        simulator._allocate_comrades(state)
        self.assertEqual(state.counts["last"], 10_000_000_000)
        self.assertEqual(state.counts["last2"], 10_000_000_020)
        self.assertEqual(state.comrades, 0)

        # Once the future requirement is met, equal comrade budgets yield
        # inverse generator counts: cost-1 receives 3x as many as cost-3.
        state.comrades = 60
        simulator._allocate_comrades(state)
        self.assertEqual(state.counts["last"], 10_000_000_030)
        self.assertEqual(state.counts["last2"], 10_000_000_030)

    def test_free_cycle_bug_and_end_exclusion(self) -> None:
        simulator = BalanceSimulator("test-bal", small_balance())
        # t=0 scripted 11. Ordinary capsules at 10, 20 and 30 seconds are
        # plastic, armored, plastic because the first entry repeats at wrap.
        self.assertEqual(simulator.free_trophies(40), 11 + 20 + 100 + 20)
        # A capsule exactly at the event end is excluded.
        self.assertEqual(simulator.free_trophies(30), 11 + 20 + 100)

    def test_schedule_expands_oneoffs_and_nonoverlapping_cycles(self) -> None:
        schedule = {
            "LteBalanceData": [
                {"BalanceId": "a", "DurationHours": 24, "ThemeId": "alpha"}
            ],
            "LteOneOff": [
                {
                    "BalanceId": "a",
                    "ThemeId": "alpha",
                    "StartTime": "2026-01-08T16:00:00",
                    "EndTime": "2026-01-09T16:00:00",
                }
            ],
            "LteSchedule": [
                {
                    "StartDayOfTheWeek": "Thursday",
                    "StartHourUTC": 16,
                    "StartTime": "2026-01-01T00:00:00",
                    "EndTime": "2026-01-23T00:00:00",
                    "LteBalanceIds": ["a"],
                }
            ],
        }
        events = expand_schedule(schedule)
        self.assertEqual(len(events), 3)
        self.assertEqual(
            [event.start.day for event in events],
            [1, 8, 15],
        )
        self.assertEqual([event.source for event in events], ["recurring", "one-off", "recurring"])

    def test_scheduled_lte_uses_exact_duration_for_warp_count(self) -> None:
        event = ScheduledLte(
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 2, tzinfo=UTC) - timedelta(minutes=1),
            "a",
            "alpha",
            "one-off",
        )
        self.assertEqual(event.duration_seconds, 86_340)
        self.assertEqual(event.continuous_warp_days, 17_268)

    def test_tsv_preserves_version_identifier_and_requested_column_order(self) -> None:
        event = ScheduledLte(
            datetime(2023, 1, 1, tzinfo=UTC),
            datetime(2023, 1, 2, tzinfo=UTC),
            "stone-bal-4",
            "stone",
            "database",
            lte_guid="guid-1",
            lte_name="stone",
            balance_version="6.20",
        )
        row = trophy_maximums.ReportRow(
            event=event,
            duration_hours=Decimal(24),
            free_trophies=10,
            totals=trophy_maximums.ScenarioTotals(
                month=20,
                year=30,
                continuous=40,
            ),
        )
        stream = io.StringIO()

        write_tsv((row,), stream)

        header, values = stream.getvalue().splitlines()
        self.assertEqual(
            header.split("\t"),
            [
                "lte_guid",
                "lte_name",
                "start_utc",
                "end_utc",
                "duration_hours",
                "balance_version",
                "balance_id",
                "theme_id",
                "event_source",
                "max_trophies_30d",
                "max_trophies_365d",
                "max_trophies_continuous",
                "free_cycle_trophies",
                "continuous_warp_days",
                "final_resources_continuous",
                "final_bottom_generators_continuous",
                "revrush_count",
                "revrush_summary",
                "optimal_wait_rank_if_trophy_revrush_else_max",
            ],
        )
        fields = values.split("\t")
        self.assertEqual(fields[5], "v6.20")
        self.assertEqual(
            fields[9:],
            ["20", "30", "40", "10", "17280", "", "", "0", "", "0"],
        )

    def test_premium_revrush_branch_and_rank_condition_are_resolved(self) -> None:
        simulator = BalanceSimulator("test-bal", small_balance())
        when = datetime(2026, 1, 1, 1, tzinfo=UTC)
        window = trophy_simulation.RevRushWindow(
            event_id="rush-1",
            display_name="Test Rush",
            start=datetime(2026, 1, 1, tzinfo=UTC),
            end=datetime(2026, 1, 2, tzinfo=UTC),
            priority=0,
            modifications=(
                trophy_simulation.RushModification(
                    "Experiments",
                    (("ExperimentId", "PROP"), ("rewards.0.value", 4)),
                    2,
                ),
                trophy_simulation.RushModification(
                    "Experiments",
                    (("ExperimentId", "DAY_WARP"), ("rewards.0.value", 172_800)),
                    1,
                ),
                trophy_simulation.RushModification(
                    "Variables",
                    (("calendar_trophy_count_multiplier", 2),),
                    1,
                ),
                trophy_simulation.RushModification(
                    "Variables",
                    (("calendar_free_gacha_cooldown", 5),),
                    1,
                ),
            ),
        )

        rank_one = trophy_simulation.effective_rush_effects(
            simulator, (window,), when, 1
        )
        rank_two = trophy_simulation.effective_rush_effects(
            simulator, (window,), when, 2
        )

        self.assertEqual(rank_one.propaganda, Decimal(2))
        self.assertEqual(rank_two.propaganda, Decimal(4))
        self.assertEqual(rank_two.trophy_multiplier, Decimal(2))
        self.assertEqual(rank_two.free_cooldown, 5)
        self.assertEqual(rank_two.one_day_warp_seconds, 172_800)

    def test_revrush_cannot_lengthen_a_faster_balance_cooldown(self) -> None:
        simulator = BalanceSimulator("test-bal", small_balance())
        when = datetime(2026, 1, 1, 1, tzinfo=UTC)
        window = trophy_simulation.RevRushWindow(
            event_id="slow-fixed-cooldown",
            display_name="Gacha Cooldown",
            start=datetime(2026, 1, 1, tzinfo=UTC),
            end=datetime(2026, 1, 2, tzinfo=UTC),
            priority=0,
            modifications=(
                trophy_simulation.RushModification(
                    "Variables",
                    (("calendar_free_gacha_cooldown", 20),),
                    1,
                ),
            ),
        )

        effects = trophy_simulation.effective_rush_effects(
            simulator, (window,), when, 1
        )

        self.assertEqual(simulator.base_free_cooldown, 10)
        self.assertEqual(effects.free_cooldown, 10)

    def test_trophy_rush_can_make_waiting_below_max_rank_optimal(self) -> None:
        simulator = BalanceSimulator("test-bal", small_balance())
        start = datetime(2026, 1, 1, tzinfo=UTC)
        event = ScheduledLte(
            start,
            start + timedelta(seconds=30),
            "test-bal",
            "test",
            "database",
        )
        window = trophy_simulation.RevRushWindow(
            event_id="rush-1",
            display_name="Trophy Rush",
            start=start + timedelta(seconds=10),
            end=start + timedelta(seconds=25),
            priority=0,
            modifications=(
                trophy_simulation.RushModification(
                    "Variables",
                    (("calendar_trophy_count_multiplier", 2),),
                    1,
                ),
            ),
        )

        result = simulator.simulate_timed_scenario(
            event,
            (window,),
            event.continuous_warp_days,
            continuous=True,
        )

        self.assertEqual(result.wait_rank, 1)

    def test_revrush_snapshot_prefers_premium_branch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rushes.json"
            path.write_text(
                """{
                  "6.37": [{
                    "id": "rush-1",
                    "displayName": "Propaganda",
                    "type": "rev_rush",
                    "isActive": true,
                    "priority": 0,
                    "startTime": "2024-07-01T00:00:00Z",
                    "endTime": "2024-07-02T00:00:00Z",
                    "tags": ["6.36", "6.37"],
                    "data": {"ModificationPairs": [{
                      "Original": {"ModificationType": "Experiments", "Overrides": [
                        {"Key": "ExperimentId", "Value": "PROP"},
                        {"Key": "rewards.0.value", "Value": 3}
                      ]},
                      "Premium": {"ModificationType": "Experiments", "Overrides": [
                        {"Key": "ExperimentId", "Value": "PROP"},
                        {"Key": "rewards.0.value", "Value": 4}
                      ]}
                    }]}
                  }]
                }""",
                encoding="utf-8",
            )

            snapshots = trophy_simulation.parse_revrush_calendars(
                trophy_simulation.load_json(path)
            )

            self.assertEqual(
                dict(snapshots["6.37"][0].modifications[0].overrides)[
                    "rewards.0.value"
                ],
                Decimal(4),
            )


if __name__ == "__main__":
    unittest.main()

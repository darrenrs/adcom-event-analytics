"""How many trophies a player could realistically earn in one event.

Simulates an event from the game's own balance file and Rev Rush calendar. Nothing
here reads or writes the archive.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any


# Raise this when a change can alter a result. Saved maximums from another version
# are then calculated again.
CALCULATOR_VERSION = 1


SECONDS_PER_DAY = 86_400
SECONDS_PER_WARP_ACTION = 5
INITIAL_LAST_GENERATORS = 10_000_000_000.0
AUTO_POST_MAX_CONDITIONS = frozenset(
    {
        "IndustryUnlocked",
        "ResearcherCardsEarnedSinceSubscription",
        "ResearchersUpgradedSinceSubscription",
        "ResourcesSpentSinceSubscription",
        "TradesSinceSubscription",
    }
)
AUTO_POST_MAX_EARNED_RESOURCES = frozenset({"darkscience"})
REWARD_PRIORITY = {"scripted": 0, "plastic": 1, "armored": 2}


class TrophySimulationError(ValueError):
    """The asset data cannot support the agreed deterministic simulation."""


@dataclass(frozen=True)
class ScheduledLte:
    start: datetime
    end: datetime
    balance_id: str
    theme_id: str
    source: str
    lte_guid: str = ""
    lte_name: str = ""
    balance_version: str = ""

    @property
    def duration_seconds(self) -> int:
        return int((self.end - self.start).total_seconds())

    @property
    def continuous_warp_days(self) -> int:
        return self.duration_seconds // SECONDS_PER_WARP_ACTION


@dataclass(frozen=True)
class IndustryModel:
    industry_id: str
    resource_id: str
    generator_ids: tuple[str, ...]
    last_generator_id: str
    last_generator_comrade_cost: int
    base_rates: tuple[Decimal, ...]
    # Each row contains (source state offset, multiplier) for one target state.
    daily_transition: tuple[tuple[tuple[int, float], ...], ...]


@dataclass(frozen=True)
class RushModification:
    modification_type: str
    overrides: tuple[tuple[str, Any], ...]
    minimum_rank: int


@dataclass(frozen=True)
class RevRushWindow:
    event_id: str
    display_name: str
    start: datetime
    end: datetime
    priority: int
    modifications: tuple[RushModification, ...]


@dataclass(frozen=True)
class RushEffects:
    propaganda: Decimal
    trophy_multiplier: Decimal
    free_cooldown: int
    one_day_warp_seconds: int


@dataclass(frozen=True)
class ScenarioResult:
    total_trophies: int
    free_trophies: int
    wait_rank: int
    state: SimulationState


@dataclass(frozen=True)
class EventSimulationResult:
    month: ScenarioResult
    year: ScenarioResult
    continuous: ScenarioResult


@dataclass
class ActiveMission:
    index: int
    earned_progress: float = 0.0


@dataclass
class SimulationState:
    counts: dict[str, float]
    comrades: float
    comrades_per_second: float
    trade_levels: dict[str, int]
    active: list[ActiveMission]
    next_mission_index: int
    completed_indexes: set[int]
    mission_trophies: Decimal
    bottom_requirement_cursor: int = 0
    production_saturated: bool = False


def load_json(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as stream:
            value = json.load(stream, parse_float=Decimal)
    except (OSError, json.JSONDecodeError) as exc:
        raise TrophySimulationError(f"could not read {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise TrophySimulationError(f"{path} must contain a JSON object")
    return value


def _decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def parse_asset_time(value: str) -> datetime:
    normalized = value if value.endswith("Z") else f"{value}Z"
    try:
        return datetime.fromisoformat(normalized.replace("Z", "+00:00")).astimezone(
            UTC
        )
    except ValueError as exc:
        raise TrophySimulationError(f"invalid schedule timestamp: {value!r}") from exc


def _target_ids(researcher: dict[str, Any]) -> set[str]:
    raw = researcher.get("TargetIds", [""])[0]
    return {target.strip().lower() for target in str(raw).split(",")}


def _researcher_value(researcher: dict[str, Any], level: int) -> Decimal:
    expo_multiplier = _decimal(researcher.get("ExpoMultiplier", 0))
    expo_growth = _decimal(researcher.get("ExpoGrowth", 0))
    base_power = _decimal(researcher.get("BasePower", 0))
    curve_modifier = _decimal(researcher.get("CurveModifier", 0))
    upgrade_power = _decimal(researcher.get("UpgradePower", 0))
    return (
        expo_multiplier * (expo_growth**level)
        + base_power
        + _decimal(level) * curve_modifier
        + _decimal(level * level) * upgrade_power
    )


def _max_researcher_levels(balance: dict[str, Any]) -> dict[str, int]:
    costs = {
        cost["Rarity"]: len(cost.get("Quantity", [])) + 1
        for cost in balance["ResearcherRankCosts"]
    }
    levels: dict[str, int] = {}
    for researcher in balance["Researchers"]:
        rarity = researcher["Rarity"]
        if rarity not in costs:
            raise TrophySimulationError(
                f"missing rank costs for researcher rarity {rarity!r}"
            )
        levels[researcher["Id"]] = costs[rarity]
    return levels


def _propaganda_multiplier(balance: dict[str, Any]) -> Decimal:
    ad = next(
        (ad for ad in balance["Ads"] if ad.get("Name") == "Propaganda Boost"),
        None,
    )
    if ad is None:
        raise TrophySimulationError("balance has no Propaganda Boost ad")
    experiment_id = ad["Rewards"][0]["RewardId"]
    experiment = next(
        (item for item in balance["Experiments"] if item.get("Id") == experiment_id),
        None,
    )
    if experiment is None:
        raise TrophySimulationError(
            f"missing Propaganda Boost experiment {experiment_id!r}"
        )
    return _decimal(experiment["Rewards"][0]["Value"])


def _generator_rate(
    generator: dict[str, Any],
    industry_id: str,
    researchers: Sequence[dict[str, Any]],
    levels: dict[str, int],
    propaganda: Decimal,
) -> Decimal:
    generator_id = generator["Id"].lower()
    industry_key = industry_id.lower()
    speed = Decimal(1)
    power = propaganda
    crit_power = _decimal(generator["Crit"]["Multiplier"])
    crit_chance = _decimal(generator["Crit"]["ChancePercent"]) / Decimal(100)

    for researcher in researchers:
        targets = _target_ids(researcher)
        value = _researcher_value(researcher, levels[researcher["Id"]])
        mod_type = researcher["ModType"]
        if mod_type == "GenManagerAndSpeedMult" and generator_id in targets:
            speed *= value
        elif mod_type == "GeneratorPayoutMultiplier" and (
            generator_id in targets or industry_key in targets
        ):
            power *= value
        elif mod_type == "GeneratorCritPowerMult" and industry_key in targets:
            crit_power *= value
        elif mod_type == "GeneratorCritChance" and industry_key in targets:
            crit_chance += value

    expected_crit = crit_chance * crit_power + Decimal(1) - crit_chance
    return (
        _decimal(generator["Generate"]["Qty"])
        / _decimal(generator["BaseCompletionTime"])
        * speed
        * power
        * expected_crit
    )


def _production_transition(
    rates: Sequence[Decimal], seconds: int
) -> tuple[tuple[tuple[int, float], ...], ...]:
    """Return the exact repeated one-second online transition for one chain.

    The tracker processes generators from the resource producer toward the
    last-unlocked generator once per simulated second.  Repeating that linear
    transition N times gives binomial coefficients along the generator chain.
    """

    if seconds < 0:
        raise TrophySimulationError("production duration must be non-negative")
    state_size = len(rates) + 1  # industry resource, then every generator
    rows: list[tuple[tuple[int, float], ...]] = []
    for target in range(state_size):
        entries: list[tuple[int, float]] = [(target, 1.0)]
        rate_product = Decimal(1)
        for distance in range(1, min(state_size - target, seconds + 1)):
            rate_product *= rates[target + distance - 1]
            multiplier = _decimal(math.comb(seconds, distance)) * rate_product
            entries.append((target + distance, float(multiplier)))
        rows.append(tuple(entries))
    return tuple(rows)


def _daily_transition(rates: Sequence[Decimal]) -> tuple[tuple[tuple[int, float], ...], ...]:
    return _production_transition(rates, SECONDS_PER_DAY)


class BalanceSimulator:
    """Simulate one current LTE balance at requested one-day-warp checkpoints."""

    def __init__(self, balance_id: str, balance: dict[str, Any]) -> None:
        self.balance_id = balance_id
        self.balance = balance
        self.missions: list[dict[str, Any]] = balance["Missions"]
        self.researcher_levels = _max_researcher_levels(balance)
        self.propaganda_experiment_id = self._propaganda_experiment_id()
        self.propaganda = _propaganda_multiplier(balance)
        self.one_day_warp_experiment_id, self.one_day_warp_seconds = (
            self._one_day_warp_experiment()
        )
        self.base_free_cooldown = int(balance["FreeGachaData"]["TimeBetweenGachas"])
        self.scripted = {
            script["GachaId"]: script for script in balance["GachaScripts"]
        }
        self.loot = {item["Id"]: item for item in balance["GachaLootTable"]}
        self.max_rank = len(balance["Ranks"])
        self.max_rank_multiplier = _decimal(
            balance["Ranks"][-1]["GachaMultiplierTrophy"]
        )
        self.industries = self._build_industries()
        self.bottom_generator_ids = {
            industry.last_generator_id for industry in self.industries
        }
        self.trades = {trade["Resource"]: trade for trade in balance["Trades"]}
        self.trade_values = {
            resource: float(self._trade_value(resource, trade))
            for resource, trade in self.trades.items()
        }
        (
            self.premax_trophies,
            self.premax_completed,
            self.initial_active_indexes,
            self.initial_next_index,
            self.premax_claim_order,
        ) = self._advance_to_max_rank()
        self.bottom_requirements = self._bottom_requirements()
        self.quantity_thresholds, self.earned_thresholds = self._production_thresholds()
        self._transition_cache: dict[
            tuple[str, int, str], tuple[tuple[tuple[int, float], ...], ...]
        ] = {}

    def _propaganda_experiment_id(self) -> str:
        ad = next(
            (ad for ad in self.balance["Ads"] if ad.get("Name") == "Propaganda Boost"),
            None,
        )
        if ad is None:
            raise TrophySimulationError("balance has no Propaganda Boost ad")
        return str(ad["Rewards"][0]["RewardId"])

    def _one_day_warp_experiment(self) -> tuple[str, int]:
        candidates: list[tuple[str, int]] = []
        for experiment in self.balance.get("Experiments", []):
            rewards = experiment.get("Rewards", [])
            if not rewards:
                continue
            reward = rewards[0]
            if reward.get("Type") != "ResourceSurge":
                continue
            seconds = int(_decimal(reward.get("Value", 0)))
            if seconds == SECONDS_PER_DAY:
                candidates.append((str(experiment["Id"]), seconds))
        if len(candidates) != 1:
            raise TrophySimulationError(
                f"{self.balance_id}: expected exactly one one-day warp experiment, "
                f"found {candidates!r}"
            )
        return candidates[0]

    def _build_industries(self) -> tuple[IndustryModel, ...]:
        all_generators = self.balance["Generators"]
        resources = self.balance["Resources"]
        researchers = self.balance["Researchers"]
        industries: list[IndustryModel] = []
        for industry_index, industry in enumerate(self.balance["Industries"]):
            generators = [
                generator
                for generator in all_generators
                if generator.get("IndustryId") == industry["Id"]
            ]
            if not generators:
                raise TrophySimulationError(
                    f"{self.balance_id}: industry {industry['Id']!r} has no generators"
                )
            if industry_index >= len(resources):
                raise TrophySimulationError(
                    f"{self.balance_id}: industry/resource positional mapping is invalid"
                )
            resource_id = resources[industry_index]["Id"]
            if generators[0]["Generate"]["Resource"].lower() != resource_id.lower():
                raise TrophySimulationError(
                    f"{self.balance_id}: industry {industry['Id']!r} does not map to "
                    f"resource {resource_id!r}"
                )
            base_rates = tuple(
                _generator_rate(
                    generator,
                    industry["Id"],
                    researchers,
                    self.researcher_levels,
                    Decimal(1),
                )
                for generator in generators
            )
            last = generators[-1]
            comrade_cost = next(
                (
                    int(_decimal(cost["Qty"]))
                    for cost in last["Cost"]
                    if cost["Resource"].lower() == "comrade"
                ),
                None,
            )
            if not comrade_cost or comrade_cost < 1:
                raise TrophySimulationError(
                    f"{self.balance_id}: last generator {last['Id']!r} has no "
                    "positive integral comrade cost"
                )
            industries.append(
                IndustryModel(
                    industry_id=industry["Id"],
                    resource_id=resource_id,
                    generator_ids=tuple(generator["Id"] for generator in generators),
                    last_generator_id=last["Id"],
                    last_generator_comrade_cost=comrade_cost,
                    base_rates=base_rates,
                    daily_transition=_daily_transition(
                        tuple(rate * self.propaganda for rate in base_rates)
                    ),
                )
            )
        return tuple(industries)

    def _trade_value(self, resource_id: str, trade: dict[str, Any]) -> Decimal:
        multiplier = Decimal(1)
        for researcher in self.balance["Researchers"]:
            if (
                researcher["ModType"] == "TradePayoutMultiplier"
                and resource_id.lower() in _target_ids(researcher)
            ):
                multiplier *= _researcher_value(
                    researcher, self.researcher_levels[researcher["Id"]]
                )
        return multiplier * _decimal(trade["ComradeAdd"])

    def _bottom_requirements(self) -> tuple[tuple[str, float], ...]:
        requirements: list[tuple[str, float]] = []
        for index, mission in enumerate(self.missions):
            if index in self.premax_completed:
                continue
            condition = mission["Condition"]
            if (
                condition["ConditionType"] == "ResourceQuantity"
                and condition.get("ConditionId") in self.bottom_generator_ids
            ):
                requirements.append(
                    (condition["ConditionId"], float(condition["Threshold"]))
                )
        return tuple(requirements)

    def _production_thresholds(
        self,
    ) -> tuple[dict[str, float], dict[str, float]]:
        quantity: dict[str, float] = {}
        earned: dict[str, float] = {}
        for index, mission in enumerate(self.missions):
            if index in self.premax_completed:
                continue
            condition = mission["Condition"]
            condition_id = condition.get("ConditionId")
            threshold = float(condition.get("Threshold", 0))
            if condition["ConditionType"] == "ResourceQuantity":
                quantity[condition_id] = max(quantity.get(condition_id, 0.0), threshold)
            elif condition["ConditionType"] == "ResourcesEarnedSinceSubscription":
                earned[condition_id] = max(earned.get(condition_id, 0.0), threshold)
        return quantity, earned

    def _rank_for_completed_count(self, completed_count: int) -> int:
        cumulative = 0
        for rank in range(1, self.max_rank):
            rank_missions = int(self.balance["Ranks"][rank]["Missions"])
            cumulative += rank_missions
            if completed_count < cumulative:
                return rank
        return self.max_rank

    def _max_rank_completion_count(self) -> int:
        # ActiveMissionCount controls how many choices are visible, not how many
        # missions are required. The unchosen slots remain active across a rank
        # boundary and can be claimed later at the higher trophy coefficient.
        return sum(int(rank["Missions"]) for rank in self.balance["Ranks"][1:])

    def _reward_kind(self, mission: dict[str, Any]) -> str:
        reward_id = mission["Reward"]["RewardId"]
        if reward_id in self.scripted:
            return "scripted"
        if reward_id in {"plastic", "armored"}:
            return reward_id
        raise TrophySimulationError(
            f"{self.balance_id}: unsupported mission reward {reward_id!r}"
        )

    def _reward_trophies(
        self, mission: dict[str, Any], rank_multiplier: Decimal
    ) -> Decimal:
        reward = mission["Reward"]
        reward_id = reward["RewardId"]
        reward_count = _decimal(reward.get("Value", 1))
        if reward_id in self.scripted:
            return _decimal(self.scripted[reward_id].get("Trophy", 0)) * reward_count
        loot = self.loot.get(reward_id)
        if loot is None:
            raise TrophySimulationError(
                f"{self.balance_id}: missing loot table entry {reward_id!r}"
            )
        # Current LTE balances have identical min/max trophy values.  TrophyMax
        # preserves the intended theoretical upper bound if that ever changes.
        return _decimal(loot["TrophyMax"]) * rank_multiplier * reward_count

    def _advance_to_max_rank(
        self,
    ) -> tuple[
        Decimal,
        frozenset[int],
        tuple[int, ...],
        int,
        tuple[tuple[int, int], ...],
    ]:
        active_count = int(self.balance["Ranks"][1]["ActiveMissionCount"])
        active = list(range(min(active_count, len(self.missions))))
        next_index = len(active)
        completed: set[int] = set()
        claim_order: list[tuple[int, int]] = []
        trophies = Decimal(0)
        target_count = self._max_rank_completion_count()

        while len(completed) < target_count:
            if not active:
                raise TrophySimulationError(
                    f"{self.balance_id}: missions ended before max rank"
                )
            chosen = min(
                active,
                key=lambda index: (
                    REWARD_PRIORITY[self._reward_kind(self.missions[index])],
                    index,
                ),
            )
            rank = self._rank_for_completed_count(len(completed))
            rank_multiplier = _decimal(
                self.balance["Ranks"][rank - 1]["GachaMultiplierTrophy"]
            )
            claim_order.append((chosen, rank))
            trophies += self._reward_trophies(
                self.missions[chosen], rank_multiplier
            )
            active.remove(chosen)
            completed.add(chosen)
            if next_index < len(self.missions):
                active.append(next_index)
                next_index += 1

        return (
            trophies,
            frozenset(completed),
            tuple(active),
            next_index,
            tuple(claim_order),
        )

    def _claims_to_reach_rank(self, rank: int) -> int:
        if not 1 <= rank <= self.max_rank:
            raise TrophySimulationError(
                f"{self.balance_id}: invalid wait rank {rank}"
            )
        return sum(
            int(self.balance["Ranks"][index]["Missions"])
            for index in range(1, rank)
        )

    def _premax_trophies_for_prefix(
        self, claim_count: int, trophy_multiplier: Decimal
    ) -> Decimal:
        total = Decimal(0)
        for mission_index, rank in self.premax_claim_order[:claim_count]:
            rank_multiplier = _decimal(
                self.balance["Ranks"][rank - 1]["GachaMultiplierTrophy"]
            )
            total += (
                self._reward_trophies(self.missions[mission_index], rank_multiplier)
                * trophy_multiplier
            )
        return total

    def _activate_postmax(self, state: SimulationState) -> None:
        state.active = [ActiveMission(index) for index in self.initial_active_indexes]
        state.next_mission_index = self.initial_next_index
        state.completed_indexes = set(self.premax_completed)

    def _fresh_state(self, *, postmax: bool = True) -> SimulationState:
        counts: dict[str, float] = {}
        for industry in self.industries:
            counts[industry.resource_id] = 0.0
            for generator_id in industry.generator_ids:
                counts[generator_id] = 0.0
            counts[industry.last_generator_id] = INITIAL_LAST_GENERATORS
        state = SimulationState(
            counts=counts,
            comrades=0.0,
            comrades_per_second=1.0,
            trade_levels={resource_id: 0 for resource_id in self.trades},
            active=[],
            next_mission_index=0,
            completed_indexes=set(),
            mission_trophies=Decimal(0),
        )
        if postmax:
            self._activate_postmax(state)
            state.mission_trophies = self.premax_trophies
        return state

    def _transition_for(
        self, industry: IndustryModel, seconds: int, propaganda: Decimal
    ) -> tuple[tuple[tuple[int, float], ...], ...]:
        if seconds == SECONDS_PER_DAY and propaganda == self.propaganda:
            return industry.daily_transition
        key = (industry.industry_id, seconds, str(propaganda))
        transition = self._transition_cache.get(key)
        if transition is None:
            transition = _production_transition(
                tuple(rate * propaganda for rate in industry.base_rates), seconds
            )
            self._transition_cache[key] = transition
        return transition

    def _produce_day(
        self,
        state: SimulationState,
        *,
        seconds: int = SECONDS_PER_DAY,
        propaganda: Decimal | None = None,
        retain_counts_after_saturation: bool = False,
    ) -> dict[str, float]:
        propaganda = propaganda if propaganda is not None else self.propaganda
        if state.production_saturated and not retain_counts_after_saturation:
            state.comrades += state.comrades_per_second * seconds
            return dict(self.earned_thresholds)

        produced: dict[str, float] = {}
        for industry in self.industries:
            keys = (industry.resource_id, *industry.generator_ids)
            previous = [state.counts[key] for key in keys]
            current: list[float] = []
            for row in self._transition_for(industry, seconds, propaganda):
                value = sum(
                    (multiplier * previous[source] for source, multiplier in row),
                    0.0,
                )
                if not math.isfinite(value):
                    raise TrophySimulationError(
                        f"{self.balance_id}: production exceeded floating-point range"
                    )
                current.append(value)
            for key, old_value, new_value in zip(keys, previous, current):
                state.counts[key] = new_value
                produced[key] = produced.get(key, 0.0) + new_value - old_value

        state.comrades += state.comrades_per_second * seconds
        produced["comrade"] = state.comrades_per_second * seconds
        return produced

    def _add_earned_progress(
        self, state: SimulationState, produced: dict[str, float]
    ) -> None:
        for active in state.active:
            condition = self.missions[active.index]["Condition"]
            if condition["ConditionType"] == "ResourcesEarnedSinceSubscription":
                active.earned_progress += produced.get(
                    condition["ConditionId"], 0.0
                )

    def _mission_is_complete(
        self, state: SimulationState, active: ActiveMission
    ) -> bool:
        condition = self.missions[active.index]["Condition"]
        condition_type = condition["ConditionType"]
        threshold = float(condition.get("Threshold", 0))
        if condition_type in AUTO_POST_MAX_CONDITIONS:
            return True
        if condition_type == "ResourcesEarnedSinceSubscription":
            # Dark science comes from the capsules opened throughout the event,
            # rather than generator production. Under the agreed post-max model,
            # those capsule-supported missions are always completable just like
            # researcher-card and researcher-upgrade missions.
            if condition.get("ConditionId") in AUTO_POST_MAX_EARNED_RESOURCES:
                return True
            return active.earned_progress >= threshold
        if condition_type == "ResourceQuantity":
            condition_id = condition["ConditionId"]
            if condition_id == "comrade":
                return state.comrades >= threshold
            return state.counts.get(condition_id, 0.0) >= threshold
        raise TrophySimulationError(
            f"{self.balance_id}: unsupported post-max condition {condition_type!r}"
        )

    def _claim_completable_missions(
        self, state: SimulationState, trophy_multiplier: Decimal = Decimal(1)
    ) -> None:
        while True:
            completable = [
                active
                for active in state.active
                if self._mission_is_complete(state, active)
            ]
            if not completable:
                return
            # Rank is already maxed, so use stable balance order as the arbitrary
            # post-max order.
            chosen = min(completable, key=lambda active: active.index)
            state.active.remove(chosen)
            state.completed_indexes.add(chosen.index)
            state.mission_trophies += self._reward_trophies(
                self.missions[chosen.index], self.max_rank_multiplier
            ) * trophy_multiplier
            if state.next_mission_index < len(self.missions):
                state.active.append(ActiveMission(state.next_mission_index))
                state.next_mission_index += 1

    def _buy_trades(self, state: SimulationState) -> None:
        for resource_id, trade in self.trades.items():
            level = state.trade_levels[resource_id]
            maximum = int(trade["MaxLevel"])
            multiplier = float(trade["CostMultiplier"])
            exponent = float(trade["CostExponent"])
            while level < maximum:
                try:
                    cost = multiplier * (exponent**level)
                except OverflowError:
                    break
                if state.counts[resource_id] < cost:
                    break
                state.counts[resource_id] -= cost
                level += 1
            state.trade_levels[resource_id] = level

        state.comrades_per_second = 1.0 + sum(
            (
                state.trade_levels[resource_id]
                * self.trade_values[resource_id]
                for resource_id in self.trades
            ),
            0.0,
        )

    def _production_is_saturated(
        self, state: SimulationState, produced: dict[str, float]
    ) -> bool:
        if any(
            state.trade_levels[resource_id] < int(trade["MaxLevel"])
            for resource_id, trade in self.trades.items()
        ):
            return False
        for condition_id, threshold in self.quantity_thresholds.items():
            if condition_id in self.bottom_generator_ids or condition_id == "comrade":
                continue
            if state.counts.get(condition_id, 0.0) < threshold:
                return False
        for condition_id, threshold in self.earned_thresholds.items():
            if produced.get(condition_id, 0.0) < threshold:
                return False
        return True

    def _allocate_comrades(self, state: SimulationState) -> None:
        by_generator = {
            industry.last_generator_id: industry for industry in self.industries
        }
        blocked_on_future_requirement = False
        while state.bottom_requirement_cursor < len(self.bottom_requirements):
            generator_id, threshold = self.bottom_requirements[
                state.bottom_requirement_cursor
            ]
            current = state.counts[generator_id]
            if current >= threshold:
                state.bottom_requirement_cursor += 1
                continue
            industry = by_generator[generator_id]
            needed = threshold - current
            affordable = int(
                state.comrades // industry.last_generator_comrade_cost
            )
            purchased = min(int(needed), affordable)
            if purchased:
                state.counts[generator_id] += purchased
                state.comrades -= (
                    purchased * industry.last_generator_comrade_cost
                )
            if state.counts[generator_id] < threshold:
                blocked_on_future_requirement = True
                break
            state.bottom_requirement_cursor += 1

        if blocked_on_future_requirement or not self.industries:
            return

        budget = state.comrades // len(self.industries)
        if budget <= 0:
            return
        for industry in self.industries:
            purchased = int(budget // industry.last_generator_comrade_cost)
            if purchased:
                state.counts[industry.last_generator_id] += purchased
                state.comrades -= (
                    purchased * industry.last_generator_comrade_cost
                )

    def simulate_checkpoints(self, checkpoints: Iterable[int]) -> dict[int, int]:
        requested = sorted(set(checkpoints))
        if not requested or requested[0] < 0:
            raise TrophySimulationError("warp-day checkpoints must be non-negative")
        state = self._fresh_state()
        results: dict[int, int] = {}
        if 0 in requested:
            results[0] = _integral_trophies(state.mission_trophies)
        remaining = [checkpoint for checkpoint in requested if checkpoint > 0]
        if not remaining:
            return results

        with localcontext() as context:
            context.prec = 100
            for day in range(1, remaining[-1] + 1):
                produced = self._produce_day(state)
                self._add_earned_progress(state, produced)
                self._claim_completable_missions(state)
                self._buy_trades(state)
                self._allocate_comrades(state)
                self._claim_completable_missions(state)
                if not state.production_saturated:
                    state.production_saturated = self._production_is_saturated(
                        state, produced
                    )

                if day in requested:
                    results[day] = _integral_trophies(state.mission_trophies)

                if len(state.completed_indexes) == len(self.missions):
                    plateau = _integral_trophies(state.mission_trophies)
                    for checkpoint in remaining:
                        if checkpoint >= day:
                            results[checkpoint] = plateau
                    break
        missing = set(requested) - results.keys()
        if missing:
            raise TrophySimulationError(
                f"{self.balance_id}: simulation missed checkpoints {sorted(missing)}"
            )
        return results

    def _trophy_window(
        self, windows: Sequence[RevRushWindow]
    ) -> RevRushWindow | None:
        trophy_windows = [
            window
            for window in windows
            if _window_has_override(
                window, variable="calendar_trophy_count_multiplier"
            )
        ]
        if len(trophy_windows) > 1:
            raise TrophySimulationError(
                f"{self.balance_id}: multiple trophy RevRush windows are not yet "
                "supported"
            )
        return trophy_windows[0] if trophy_windows else None

    def _claim_premax_range(
        self,
        state: SimulationState,
        start: int,
        end: int,
        when: datetime,
        windows: Sequence[RevRushWindow],
    ) -> None:
        for position in range(start, end):
            mission_index, rank = self.premax_claim_order[position]
            effects = effective_rush_effects(self, windows, when, rank)
            rank_multiplier = _decimal(
                self.balance["Ranks"][rank - 1]["GachaMultiplierTrophy"]
            )
            state.mission_trophies += (
                self._reward_trophies(self.missions[mission_index], rank_multiplier)
                * effects.trophy_multiplier
            )

    def _timed_premax_trophies(
        self,
        event: ScheduledLte,
        windows: Sequence[RevRushWindow],
        wait_rank: int,
    ) -> Decimal:
        trophy_window = self._trophy_window(windows)
        prefix_count = self._claims_to_reach_rank(wait_rank)
        state = self._fresh_state(postmax=False)
        self._claim_premax_range(
            state, 0, prefix_count, event.start, windows
        )
        if wait_rank < self.max_rank:
            if trophy_window is None:
                raise TrophySimulationError(
                    f"{self.balance_id}: a sub-max wait rank requires a trophy Rush"
                )
            self._claim_premax_range(
                state,
                prefix_count,
                len(self.premax_claim_order),
                trophy_window.start,
                windows,
            )
        return state.mission_trophies

    def _waiting_production_signature(
        self,
        event: ScheduledLte,
        windows: Sequence[RevRushWindow],
        wait_rank: int,
    ) -> tuple[tuple[str, int], ...]:
        trophy_window = self._trophy_window(windows)
        limit = trophy_window.start if trophy_window is not None else event.end
        points = {event.start}
        for window in windows:
            if event.start < window.start < limit:
                points.add(window.start)
            if event.start < window.end < limit:
                points.add(window.end)
        signature: list[tuple[str, int]] = []
        for point in sorted(points):
            effects = effective_rush_effects(
                self, windows, point, wait_rank
            )
            signature.append((str(effects.propaganda), effects.one_day_warp_seconds))
        return tuple(signature)

    def _simulate_action_schedule(
        self,
        event: ScheduledLte,
        windows: Sequence[RevRushWindow],
        action_offsets: Iterable[int],
        wait_rank: int,
        *,
        defer_postmax: bool,
        retain_counts_after_saturation: bool,
    ) -> tuple[SimulationState, int]:
        trophy_window = self._trophy_window(windows)
        trophy_start = trophy_window.start if trophy_window is not None else None
        prefix_count = self._claims_to_reach_rank(wait_rank)
        state = self._fresh_state(postmax=False)
        self._claim_premax_range(
            state, 0, prefix_count, event.start, windows
        )
        reached_max = wait_rank == self.max_rank
        if reached_max:
            self._activate_postmax(state)
        current_rank = self.max_rank if reached_max else wait_rank
        last_when = event.start

        for offset in action_offsets:
            when = event.start + timedelta(seconds=offset)
            if when >= event.end:
                break
            last_when = when
            if (
                not reached_max
                and trophy_start is not None
                and when >= trophy_start
            ):
                self._claim_premax_range(
                    state,
                    prefix_count,
                    len(self.premax_claim_order),
                    trophy_start,
                    windows,
                )
                self._activate_postmax(state)
                reached_max = True
                current_rank = self.max_rank
                effects = effective_rush_effects(
                    self, windows, trophy_start, current_rank
                )
                self._claim_completable_missions(
                    state, effects.trophy_multiplier
                )

            effects = effective_rush_effects(self, windows, when, current_rank)
            produced = self._produce_day(
                state,
                seconds=effects.one_day_warp_seconds,
                propaganda=effects.propaganda,
                retain_counts_after_saturation=retain_counts_after_saturation,
            )
            if reached_max:
                self._add_earned_progress(state, produced)
                should_claim = not (
                    defer_postmax
                    and trophy_start is not None
                    and when < trophy_start
                )
                if should_claim:
                    self._claim_completable_missions(
                        state, effects.trophy_multiplier
                    )
            self._buy_trades(state)
            self._allocate_comrades(state)
            if reached_max and should_claim:
                self._claim_completable_missions(
                    state, effects.trophy_multiplier
                )
            if not state.production_saturated:
                state.production_saturated = self._production_is_saturated(
                    state, produced
                )
            if (
                not retain_counts_after_saturation
                and reached_max
                and len(state.completed_indexes) == len(self.missions)
            ):
                break

        # A fixed batch can end before a later trophy window. Claims and free
        # capsules still occur on the wall-clock timeline through LTE end.
        if not reached_max and trophy_start is not None and trophy_start < event.end:
            self._claim_premax_range(
                state,
                prefix_count,
                len(self.premax_claim_order),
                trophy_start,
                windows,
            )
            self._activate_postmax(state)
            reached_max = True
            current_rank = self.max_rank
            last_when = trophy_start
        if reached_max:
            claim_time = min(event.end - timedelta(microseconds=1), last_when)
            effects = effective_rush_effects(
                self, windows, claim_time, current_rank
            )
            self._claim_completable_missions(state, effects.trophy_multiplier)
        return state, current_rank

    def _free_trophies_timed(
        self,
        event: ScheduledLte,
        windows: Sequence[RevRushWindow],
        wait_rank: int,
    ) -> int:
        trophy_window = self._trophy_window(windows)
        trophy_start = trophy_window.start if trophy_window is not None else None

        def rank_at(when: datetime) -> int:
            if trophy_start is not None and when >= trophy_start:
                return self.max_rank
            return wait_rank

        def trophy_at(when: datetime) -> Decimal:
            return effective_rush_effects(
                self, windows, when, rank_at(when)
            ).trophy_multiplier

        free_cycle = self.balance["GachaFreeCycle"][0]
        script_id = free_cycle["ScriptId"]
        if script_id not in self.scripted:
            raise TrophySimulationError(
                f"{self.balance_id}: missing first-free script {script_id!r}"
            )
        total = (
            _decimal(self.scripted[script_id].get("Trophy", 0))
            * trophy_at(event.start)
        )
        cycle = list(free_cycle["Cycle"])
        if not cycle:
            raise TrophySimulationError(f"{self.balance_id}: empty free cycle")
        # TODO: Verify whether the client still repeats the first ordinary
        # capsule at the cycle boundary. The legacy maximizer modeled this bug.
        effective_cycle = [*cycle, cycle[0]]

        boundaries = sorted(
            {
                max(event.start, window.start)
                for window in windows
                if _window_has_override(
                    window, variable="calendar_free_gacha_cooldown"
                )
                and event.start < window.start < event.end
            }
            | ({trophy_start} if trophy_start is not None else set())
        )
        generated: list[tuple[datetime, datetime]] = []
        stockpile_targets: set[datetime] = set()
        current_time = event.start
        current_interval = effective_rush_effects(
            self, windows, current_time, rank_at(current_time)
        ).free_cooldown
        next_capsule = current_time + timedelta(seconds=current_interval)
        boundary_index = 0
        while next_capsule < event.end:
            boundary = (
                boundaries[boundary_index]
                if boundary_index < len(boundaries)
                else None
            )
            if boundary is not None and boundary < next_capsule:
                old_interval = current_interval
                current_interval = effective_rush_effects(
                    self, windows, boundary, rank_at(boundary)
                ).free_cooldown
                if current_interval < old_interval:
                    # The agreed stockpile behavior makes the shortened timer
                    # start immediately at activation.
                    stockpile_targets.add(boundary)
                    next_capsule = boundary + timedelta(seconds=current_interval)
                boundary_index += 1
                continue
            open_time = next_capsule
            generated.append((next_capsule, open_time))
            current_time = next_capsule
            current_interval = effective_rush_effects(
                self, windows, current_time, rank_at(current_time)
            ).free_cooldown
            next_capsule = current_time + timedelta(seconds=current_interval)
            while (
                boundary_index < len(boundaries)
                and boundaries[boundary_index] <= current_time
            ):
                boundary_index += 1

        max_stack = int(self.balance["FreeGachaData"].get("MaxStackCount", 1))
        hold_targets = sorted(
            stockpile_targets
            | ({trophy_start} if trophy_start is not None else set())
        )
        for target in hold_targets:
            candidates = [
                index
                for index, (available, opened) in enumerate(generated)
                if available < target and opened < target
            ][-max_stack:]
            for index in candidates:
                available, _ = generated[index]
                generated[index] = (available, target)

        for index, (_, opened) in enumerate(generated):
            reward_id = effective_cycle[index % len(effective_cycle)]
            loot = self.loot.get(reward_id)
            if loot is None:
                raise TrophySimulationError(
                    f"{self.balance_id}: free cycle references {reward_id!r}"
                )
            rank = rank_at(opened)
            rank_multiplier = _decimal(
                self.balance["Ranks"][rank - 1]["GachaMultiplierTrophy"]
            )
            total += (
                _decimal(loot["TrophyMax"])
                * rank_multiplier
                * trophy_at(opened)
            )
        return _integral_trophies(total)

    def _candidate_batch_starts(
        self,
        event: ScheduledLte,
        windows: Sequence[RevRushWindow],
        action_count: int,
    ) -> tuple[int, ...]:
        span = max(0, (action_count - 1) * SECONDS_PER_WARP_ACTION)
        latest = max(0, event.duration_seconds - 1 - span)
        candidates = {0, latest}
        for window in windows:
            for boundary in (window.start, window.end):
                offset = int((boundary - event.start).total_seconds())
                candidates.add(min(latest, max(0, offset)))
                candidates.add(min(latest, max(0, offset - span)))
        return tuple(sorted(candidates))

    def simulate_timed_scenario(
        self,
        event: ScheduledLte,
        windows: Sequence[RevRushWindow],
        action_count: int,
        *,
        continuous: bool,
    ) -> ScenarioResult:
        trophy_window = self._trophy_window(windows)
        wait_ranks = (
            range(1, self.max_rank + 1)
            if trophy_window is not None
            else (self.max_rank,)
        )
        schedules: list[Iterable[int]]
        if continuous:
            schedules = [
                range(
                    0,
                    action_count * SECONDS_PER_WARP_ACTION,
                    SECONDS_PER_WARP_ACTION,
                )
            ]
        else:
            schedules = [
                range(
                    start,
                    start + action_count * SECONDS_PER_WARP_ACTION,
                    SECONDS_PER_WARP_ACTION,
                )
                for start in self._candidate_batch_starts(
                    event, windows, action_count
                )
            ]

        best: ScenarioResult | None = None
        best_spec: tuple[int, bool, Iterable[int]] | None = None
        free_by_rank: dict[int, int] = {}
        waiting_cache: dict[
            tuple[Any, ...], tuple[Decimal, SimulationState]
        ] = {}
        for wait_rank in wait_ranks:
            defer_options = (
                (False, True)
                if trophy_window is not None and wait_rank == self.max_rank
                else (False,)
            )
            for defer_postmax in defer_options:
                for schedule in schedules:
                    premax_trophies = self._timed_premax_trophies(
                        event, windows, wait_rank
                    )
                    cache_key: tuple[Any, ...] | None = None
                    if trophy_window is not None and wait_rank < self.max_rank:
                        cache_key = (
                            self._waiting_production_signature(
                                event, windows, wait_rank
                            ),
                            schedule.start,
                            schedule.stop,
                            schedule.step,
                        )
                    cached = waiting_cache.get(cache_key) if cache_key is not None else None
                    if cached is None:
                        state, _ = self._simulate_action_schedule(
                            event,
                            windows,
                            schedule,
                            wait_rank,
                            defer_postmax=defer_postmax,
                            retain_counts_after_saturation=(
                                continuous and trophy_window is None
                            ),
                        )
                        postmax_trophies = (
                            state.mission_trophies - premax_trophies
                        )
                        if cache_key is not None:
                            waiting_cache[cache_key] = (postmax_trophies, state)
                    else:
                        postmax_trophies, state = cached
                    free = free_by_rank.get(wait_rank)
                    if free is None:
                        free = self._free_trophies_timed(
                            event, windows, wait_rank
                        )
                        free_by_rank[wait_rank] = free
                    total = free + _integral_trophies(
                        premax_trophies + postmax_trophies
                    )
                    candidate = ScenarioResult(
                        total_trophies=total,
                        free_trophies=free,
                        wait_rank=wait_rank,
                        state=state,
                    )
                    if (
                        best is None
                        or total > best.total_trophies
                        or (
                            total == best.total_trophies
                            and wait_rank > best.wait_rank
                        )
                    ):
                        best = candidate
                        best_spec = (wait_rank, defer_postmax, schedule)
        assert best is not None
        if continuous and trophy_window is not None:
            assert best_spec is not None
            wait_rank, defer_postmax, schedule = best_spec
            final_state, _ = self._simulate_action_schedule(
                event,
                windows,
                schedule,
                wait_rank,
                defer_postmax=defer_postmax,
                retain_counts_after_saturation=True,
            )
            best = ScenarioResult(
                total_trophies=best.total_trophies,
                free_trophies=best.free_trophies,
                wait_rank=best.wait_rank,
                state=final_state,
            )
        return best

    def free_trophies(self, duration_seconds: int) -> int:
        if duration_seconds <= 0:
            raise TrophySimulationError("LTE duration must be positive")
        free_cycle = self.balance["GachaFreeCycle"][0]
        script_id = free_cycle["ScriptId"]
        if script_id not in self.scripted:
            raise TrophySimulationError(
                f"{self.balance_id}: missing first-free script {script_id!r}"
            )
        total = _decimal(self.scripted[script_id].get("Trophy", 0))
        interval = int(self.balance["FreeGachaData"]["TimeBetweenGachas"])
        ordinary_count = (duration_seconds - 1) // interval
        cycle = list(free_cycle["Cycle"])
        if not cycle:
            raise TrophySimulationError(f"{self.balance_id}: empty free cycle")

        # TODO: Verify whether the client still repeats the first ordinary
        # capsule at the cycle boundary.  The legacy maximizer modeled this
        # observed bug, so the report intentionally preserves it for now.
        effective_cycle = [*cycle, cycle[0]]
        for index in range(ordinary_count):
            reward_id = effective_cycle[index % len(effective_cycle)]
            loot = self.loot.get(reward_id)
            if loot is None:
                raise TrophySimulationError(
                    f"{self.balance_id}: free cycle references {reward_id!r}"
                )
            total += _decimal(loot["TrophyMax"]) * self.max_rank_multiplier
        return _integral_trophies(total)


def _integral_trophies(value: Decimal) -> int:
    integral = value.to_integral_value()
    if value != integral:
        raise TrophySimulationError(f"non-integral trophy result: {value}")
    return int(integral)


def parse_revrush_calendars(
    raw: Mapping[str, Any],
) -> dict[str, tuple[RevRushWindow, ...]]:
    """Read the calendar of each game version: {version: [event, ...]}."""

    snapshots: dict[str, tuple[RevRushWindow, ...]] = {}
    for version, raw_events in raw.items():
        if not isinstance(raw_events, list):
            raise TrophySimulationError(
                f"RevRush snapshot {version!r} must contain a list"
            )
        windows: list[RevRushWindow] = []
        for raw_event in raw_events:
            if (
                not isinstance(raw_event, dict)
                or raw_event.get("type") != "rev_rush"
                or not raw_event.get("isActive", False)
            ):
                continue
            data = raw_event.get("data", {})
            modifications: list[RushModification] = []
            for pair in data.get("ModificationPairs", []):
                # Premium is an alternative branch within a pair. Original-only
                # pairs remain active when premium has been purchased.
                selected = pair.get("Premium") or pair.get("Original")
                if not selected:
                    continue
                minimum_rank = 1
                for condition in selected.get("EnableConditions", []):
                    if condition.get("ConditionType") != "RankReached":
                        raise TrophySimulationError(
                            f"unsupported RevRush condition in {raw_event.get('id')}: "
                            f"{condition!r}"
                        )
                    # A condition without a threshold applies from rank 1.
                    minimum_rank = max(
                        minimum_rank, int(condition.get("Threshold", 1))
                    )
                modifications.append(
                    RushModification(
                        modification_type=str(selected.get("ModificationType", "")),
                        overrides=tuple(
                            (str(override["Key"]), override.get("Value"))
                            for override in selected.get("Overrides", [])
                        ),
                        minimum_rank=minimum_rank,
                    )
                )
            windows.append(
                RevRushWindow(
                    event_id=str(raw_event["id"]),
                    display_name=str(raw_event.get("displayName") or data.get("ID") or raw_event["id"]),
                    start=parse_asset_time(str(raw_event["startTime"])),
                    end=parse_asset_time(str(raw_event["endTime"])),
                    priority=int(raw_event.get("priority", 0)),
                    modifications=tuple(modifications),
                )
            )
        snapshots[str(version)] = tuple(windows)
    return snapshots


def resolve_revrush_windows(
    event: ScheduledLte,
    snapshots: dict[str, tuple[RevRushWindow, ...]],
    raw: Mapping[str, Any],
) -> tuple[RevRushWindow, ...]:
    windows = snapshots.get(event.balance_version)
    if windows is None and event.balance_version == "6.36":
        # The first archived payload is signed 6.37 but contains the initial
        # July 2024 events tagged for 6.36. Recover only that explicit tagged
        # fallback rather than treating a later snapshot as generally valid.
        recovered: dict[str, RevRushWindow] = {}
        for snapshot_version in sorted(raw, key=lambda value: tuple(map(int, value.split(".")))):
            raw_events = raw[snapshot_version]
            parsed_by_id = {
                window.event_id: window
                for window in snapshots.get(snapshot_version, ())
            }
            for raw_event in raw_events:
                if event.balance_version in raw_event.get("tags", []):
                    window = parsed_by_id.get(str(raw_event.get("id")))
                    if window is not None:
                        recovered[window.event_id] = window
            if recovered:
                break
        windows = tuple(recovered.values())
    elif windows is None:
        windows = ()
    return tuple(
        sorted(
            (
                window
                for window in windows
                if window.start < event.end and event.start < window.end
            ),
            key=lambda window: (window.start, window.end, window.event_id),
        )
    )


def effective_rush_effects(
    simulator: BalanceSimulator,
    windows: Sequence[RevRushWindow],
    when: datetime,
    rank: int,
) -> RushEffects:
    values: dict[tuple[str, str], Any] = {}
    sources: dict[tuple[str, str], str] = {}
    for window in windows:
        if not (window.start <= when < window.end):
            continue
        for modification in window.modifications:
            if rank < modification.minimum_rank:
                continue
            overrides = dict(modification.overrides)
            targets: list[tuple[tuple[str, str], Any]] = []
            if modification.modification_type == "Variables":
                for key in (
                    "calendar_trophy_count_multiplier",
                    "calendar_free_gacha_cooldown",
                ):
                    if key in overrides:
                        targets.append((("variable", key), overrides[key]))
            elif modification.modification_type == "Experiments":
                experiment_id = str(overrides.get("ExperimentId", ""))
                if "rewards.0.value" in overrides and experiment_id in {
                    simulator.propaganda_experiment_id,
                    simulator.one_day_warp_experiment_id,
                }:
                    targets.append(
                        (("experiment", experiment_id), overrides["rewards.0.value"])
                    )
            for target, value in targets:
                if target in values and values[target] != value:
                    # Calendar snapshots contain deliberate overlaps between
                    # LTE and Evergreen promotions. For an upper-bound report,
                    # use the strongest simultaneously available value: larger
                    # production/trophy/warp values and the shorter cooldown.
                    if target == (
                        "variable",
                        "calendar_free_gacha_cooldown",
                    ):
                        chosen = min(_decimal(values[target]), _decimal(value))
                    else:
                        chosen = max(_decimal(values[target]), _decimal(value))
                    values[target] = chosen
                    if chosen == _decimal(value):
                        sources[target] = window.display_name
                else:
                    values[target] = value
                    sources[target] = window.display_name

    return RushEffects(
        propaganda=_decimal(
            values.get(("experiment", simulator.propaganda_experiment_id), simulator.propaganda)
        ),
        trophy_multiplier=_decimal(
            values.get(("variable", "calendar_trophy_count_multiplier"), 1)
        ),
        # A cooldown RevRush is a benefit. Some short LTE balances already
        # have a faster free-capsule timer than the calendar's fixed premium
        # value, so never let the override lengthen their existing cooldown.
        free_cooldown=int(
            min(
                _decimal(simulator.base_free_cooldown),
                _decimal(
                    values.get(
                        ("variable", "calendar_free_gacha_cooldown"),
                        simulator.base_free_cooldown,
                    )
                ),
            )
        ),
        one_day_warp_seconds=int(
            _decimal(
                values.get(
                    ("experiment", simulator.one_day_warp_experiment_id),
                    simulator.one_day_warp_seconds,
                )
            )
        ),
    )


def _window_has_override(
    window: RevRushWindow,
    *,
    variable: str | None = None,
    experiment: str | None = None,
) -> bool:
    for modification in window.modifications:
        overrides = dict(modification.overrides)
        if variable is not None and (
            modification.modification_type == "Variables"
            and variable in overrides
        ):
            return True
        if experiment is not None and (
            modification.modification_type == "Experiments"
            and str(overrides.get("ExperimentId")) == experiment
            and "rewards.0.value" in overrides
        ):
            return True
    return False


def simulate_event(
    balance: dict[str, Any],
    event: ScheduledLte,
    windows: Sequence[RevRushWindow],
) -> EventSimulationResult:
    simulator = BalanceSimulator(f"{event.balance_version}:{event.balance_id}", balance)
    return EventSimulationResult(
        month=simulator.simulate_timed_scenario(event, windows, 30, continuous=False),
        year=simulator.simulate_timed_scenario(event, windows, 365, continuous=False),
        continuous=simulator.simulate_timed_scenario(
            event, windows, event.continuous_warp_days, continuous=True
        ),
    )
